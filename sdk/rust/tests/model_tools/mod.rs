use super::*;
use clickhouse_loom::{tool_definitions, ToolFormat, TOOL_NAMES};

mod run_notes;

fn note_receipt() -> Value {
    json!({"block_key":"scratchpad","version":VERSION,"char_limit":4000,"value_length":400,"fill_ratio":0.1})
}

fn offload_receipt(pointer: &str) -> Value {
    json!({"pointer":pointer,"blob_key":"log","content_bytes":100,"content_chars":100,
        "sha256":"hash","summary":"log","expires_at":"2026-01-01T00:00:00Z"})
}

#[tokio::test]
async fn malformed_receipts_are_refused_without_retrying_writes() {
    let mut bad_note = note_receipt();
    bad_note["version"] = json!("not a version");
    let cases = [
        ("loom_note", json!({"addition":"note"}), json!({})),
        ("loom_note", json!({"addition":"note"}), bad_note),
        ("loom_read_parked", json!({"blob_key":"log"}), json!({})),
        (
            "loom_read_parked",
            json!({"blob_key":"log"}),
            json!({"found":"false","blob_key":"log"}),
        ),
        (
            "loom_read_parked",
            json!({"blob_key":"log"}),
            json!({"found":false}),
        ),
        (
            "loom_remember",
            json!({"memory_key":"k","value":"v"}),
            json!({"version":"wrong"}),
        ),
        (
            "loom_recall",
            json!({"query":"q"}),
            json!({"results":[],"embedding_model":false}),
        ),
        ("loom_ask", json!({"query":"q"}), json!({"answer":true})),
        (
            "loom_offload",
            json!({"content":"c","summary":"s"}),
            json!({"pointer":"pointer"}),
        ),
    ];
    let server = Server::new(cases.iter().map(|(_, _, r)| response(200, r, "")).collect());
    let tools = server.client().tools();
    for (name, args, _) in cases {
        assert!(
            matches!(
                tools.execute(name, &args).await,
                Err(Error::Protocol { status: 200, .. })
            ),
            "{name}"
        );
        assert!(server.request().await.line.starts_with("POST /v1/"));
    }
    assert!(server.requests.lock().await.try_recv().is_err());
}

#[tokio::test]
async fn fetch_regex_pagination_and_limit_boundaries_follow_the_definition() {
    for format in [
        ToolFormat::Generic,
        ToolFormat::Anthropic,
        ToolFormat::OpenAi,
    ] {
        let defs = tool_definitions(format);
        let schema = match format {
            ToolFormat::Generic => &defs[4]["parameters"],
            ToolFormat::Anthropic => &defs[4]["input_schema"],
            ToolFormat::OpenAi => &defs[4]["function"]["parameters"],
        };
        let description = schema["properties"]["offset"]["description"]
            .as_str()
            .unwrap();
        assert!(description.contains("without pattern"));
        assert!(description.contains("matching lines to skip"));
        assert_eq!(schema["properties"]["limit"]["maximum"], 64000);
        assert_eq!(schema["properties"]["limit"]["default"], 4000);
    }
    let server = Server::new(vec![response(
        200,
        json!({"found":true,"blob_key":"log",
        "content":"5: match three","offset":2,"next_offset":-1,"matched_lines":3}),
        "",
    )]);
    let tools = server.client().tools();
    let out: Value = serde_json::from_str(
        &tools
            .execute(
                "loom_read_parked",
                &json!({
        "blob_key":"log","pattern":"match","offset":2,"limit":64000}),
            )
            .await
            .unwrap(),
    )
    .unwrap();
    assert_eq!(out["content"], "5: match three");
    assert_eq!(out["next_offset"], -1);
    assert_eq!(out["matched_lines"], 3);
    let sent = server.request().await;
    assert_eq!(sent.body["offset"], 2);
    assert_eq!(sent.body["pattern"], "match");
    assert_eq!(sent.body["limit"], 64000);
    assert!(matches!(
        tools
            .execute("loom_read_parked", &json!({"blob_key":"log","limit":64001}))
            .await,
        Err(Error::Input(_))
    ));
    assert!(server.requests.lock().await.try_recv().is_err());
}

#[cfg(feature = "blocking")]
#[test]
fn blocking_tools_validate_receipts_and_fetch_limits() {
    let server = Server::new(vec![
        response(200, json!({}), ""),
        response(200, json!({"found":"false","blob_key":"log"}), ""),
        response(200, json!({"found":false,"blob_key":"log"}), ""),
    ]);
    let tools = clickhouse_loom::blocking::Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("")
        .build()
        .unwrap()
        .tools();
    assert!(matches!(
        tools.execute("loom_note", &json!({"addition":"note"})),
        Err(Error::Protocol { .. })
    ));
    assert!(matches!(
        tools.execute("loom_read_parked", &json!({"blob_key":"log"})),
        Err(Error::Protocol { .. })
    ));
    assert!(tools
        .execute("loom_read_parked", &json!({"blob_key":"log","limit":64000}))
        .unwrap()
        .contains("expired or never stored"));
    assert!(matches!(
        tools.execute("loom_read_parked", &json!({"blob_key":"log","limit":64001})),
        Err(Error::Input(_))
    ));
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap();
    for _ in 0..3 {
        runtime.block_on(server.request());
    }
    assert!(runtime.block_on(server.requests.lock()).try_recv().is_err());
}

#[tokio::test]
async fn tools_bind_run_writes_but_reads_do_not_filter_to_the_current_run() {
    let server = Server::new(vec![
        response(
            200,
            json!({"run_id":"tools-run","started_at":"2026-01-01T00:00:00Z"}),
            "",
        ),
        response(200, json!({"memory_id":"m","version":1}), ""),
        response(200, json!({"results":[],"embedding_model":"test"}), ""),
        response(200, run_notes::render_receipt("run note"), ""),
        response(
            200,
            json!({"answer":"fact","memory_keys":["key"],"abstain":false}),
            "",
        ),
        response(
            200,
            json!({"run_id":"tools-run","status":"completed","duration_ms":1}),
            "",
        ),
    ]);
    let mut run = server.client().start_run("task").await.unwrap();
    server.request().await;
    let tools = run.client().tools();
    tools
        .execute("loom_remember", &json!({"memory_key":"key","value":"fact"}))
        .await
        .unwrap();
    assert_eq!(server.request().await.body["run_id"], "tools-run");
    for name in ["loom_recall", "loom_ask"] {
        tools.execute(name, &json!({"query":"q"})).await.unwrap();
        let sent = server.request().await;
        assert!(sent.body.get("run_id").is_none());
        assert_eq!(sent.headers["x-loom-run-id"], "tools-run");
        if name == "loom_recall" {
            let rendered = server.request().await;
            assert!(rendered.line.contains("/working_memory.render "));
            assert_eq!(rendered.body["run_id"], "tools-run");
        }
    }
    run.complete("fact").await.unwrap();
    assert_eq!(server.request().await.body["memories_used"], json!([]));
    assert!(tools
        .execute("loom_note", &json!({"addition":"late"}))
        .await
        .is_err());
    assert!(server.requests.lock().await.try_recv().is_err());
}

#[tokio::test]
async fn tool_reads_mark_protection_before_the_next_tool_write() {
    let server = Server::new(vec![response(
        200,
        json!({"results":[],"embedding_model":"test","mirrored":true}),
        "",
    )]);
    let store = super::session_protection::TestStore::clean();
    let tools = super::session_protection::protected_client(&server, &store, true)
        .with_automatic_capture()
        .tools();
    tools
        .execute("loom_recall", &json!({"query":"q"}))
        .await
        .unwrap();
    server.request().await;
    assert!(store.is_protected());
    assert!(matches!(
        tools
            .execute("loom_note", &json!({"addition":"note"}))
            .await,
        Err(Error::AutomaticCaptureSuppressed)
    ));
    assert!(server.requests.lock().await.try_recv().is_err());
}

#[tokio::test]
async fn malformed_server_results_are_protocol_errors() {
    let server = Server::new(vec![response(200, json!("not an object"), "")]);
    assert!(matches!(
        server
            .client()
            .tools()
            .execute("loom_remember", &json!({"memory_key":"k","value":"v"}))
            .await,
        Err(Error::Protocol { .. })
    ));
}

#[test]
fn provider_definitions_share_schemas_and_hide_identity() {
    let generic = tool_definitions(ToolFormat::Generic);
    let openai = tool_definitions(ToolFormat::OpenAi);
    let anthropic = tool_definitions(ToolFormat::Anthropic);
    assert_eq!(generic.len(), 6);
    for (i, name) in TOOL_NAMES.iter().enumerate() {
        assert_eq!(generic[i]["name"], *name);
        assert_eq!(openai[i]["type"], "function");
        assert_eq!(openai[i]["function"]["strict"], false);
        assert_eq!(
            openai[i]["function"]["parameters"],
            generic[i]["parameters"]
        );
        assert_eq!(anthropic[i]["input_schema"], generic[i]["parameters"]);
        assert_eq!(generic[i]["parameters"]["additionalProperties"], false);
        for field in [
            "org",
            "namespace",
            "agent",
            "user_id",
            "session_id",
            "run_id",
        ] {
            assert!(generic[i]["parameters"]["properties"].get(field).is_none());
        }
    }
    assert_eq!(
        generic[1]["parameters"]["properties"]["top_k"]["type"],
        "integer"
    );
}

#[test]
fn subsets_and_budget_configuration_are_checked() {
    let tools = Client::builder("org", "ns", "bot")
        .api_key("")
        .build()
        .unwrap()
        .tools();
    assert!(tools.clone().only(["loom_update"]).is_err());
    assert!(tools.clone().max_result_chars(1).is_err());
    let subset = tools
        .clone()
        .only(["loom_note", "loom_recall", "loom_note"])
        .unwrap();
    assert!(subset.has("loom_note"));
    assert!(!subset.has("loom_remember"));
    assert_eq!(subset.definitions(ToolFormat::Generic).len(), 2);
    assert!(tools
        .only(Vec::<String>::new())
        .unwrap()
        .definitions(ToolFormat::Generic)
        .is_empty());
}

#[tokio::test]
async fn six_verbs_execute_with_application_identity() {
    let replies = [
        json!({"memory_id":"m1", "version":VERSION, "memory_key":"fact", "conflict_verdict":"accepted"}),
        json!({"results":[{"memory_key":"fact", "memory_type":"semantic", "distance":0.01,"content_excerpt":"A fact", "similarity":0.98765}], "embedding_model":"test","abstain":false}),
        json!({"answer":"A fact", "abstain":false, "memory_keys":["fact"]}),
        offload_receipt("parked log"),
        json!({"found":true,"blob_key":"log","content":"line 2", "next_offset":6, "matched_lines":2}),
        note_receipt(),
    ];
    let server = Server::new(replies.into_iter().map(|r| response(200, r, "")).collect());
    let tools = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("token")
        .user_id("user")
        .session_id("session")
        .run_id("run")
        .build()
        .unwrap()
        .tools();
    let cases = [
        (
            "loom_remember",
            json!({"memory_key":"fact","value":"A fact","files":[],"tags":["tag"],"source_resource_id":"source"}),
            "memory.set",
        ),
        (
            "loom_recall",
            json!({"query":"fact","top_k":"5.0"}),
            "memory.search",
        ),
        ("loom_ask", json!({"query":"fact?"}), "memory.ask"),
        (
            "loom_offload",
            json!({"content":"log content", "summary":"log", "blob_key":"log"}),
            "context.offload",
        ),
        (
            "loom_read_parked",
            json!({"blob_key":"log", "pattern":"line", "offset":0,"limit":100}),
            "context.fetch",
        ),
        (
            "loom_note",
            json!({"addition":"Plan next step"}),
            "working_memory.append",
        ),
    ];
    let mut outputs = Vec::new();
    for (name, args, op) in cases {
        outputs.push(tools.execute(name, &args.to_string()).await.unwrap());
        let sent = server.request().await;
        assert!(sent.line.starts_with(&format!("POST /v1/{op} ")));
        assert_eq!(sent.headers["authorization"], "Bearer token");
        assert_eq!(sent.body["org"], "org");
        assert_eq!(sent.body["namespace"], "ns");
        assert_eq!(sent.body["user_id"], "user");
        assert_eq!(sent.body["session_id"], "session");
        if matches!(name, "loom_recall" | "loom_ask") {
            assert_eq!(sent.body["run_id"], "run");
        }
        if name == "loom_recall" {
            assert_eq!(sent.body["agent"], "bot");
            assert_eq!(sent.body["bodies"], "full");
            assert_eq!(sent.body["explain"], false);
            assert_eq!(sent.body["top_k"], 5);
        }
        if name == "loom_remember" {
            assert_eq!(sent.body["agent"], "bot");
            assert_eq!(sent.body["run_id"], "run");
            assert_eq!(sent.body["files"], json!([]));
            assert_eq!(sent.body["tags"], json!(["tag"]));
            assert_eq!(sent.body["source_resource_id"], "source");
        }
    }
    let stored: Value = serde_json::from_str(&outputs[0]).unwrap();
    assert_eq!(stored["stored"], true);
    assert_eq!(stored["version"], VERSION);
    assert_eq!(stored["verdict"], "accepted");
    let recalled: Value = serde_json::from_str(&outputs[1]).unwrap();
    assert_eq!(recalled["memories"][0]["content"], "A fact");
    assert_eq!(recalled["memories"][0]["similarity"], 0.988);
    assert_eq!(
        serde_json::from_str::<Value>(&outputs[2]).unwrap()["cited"],
        json!(["fact"])
    );
    assert_eq!(outputs[3], "parked log");
    assert_eq!(
        serde_json::from_str::<Value>(&outputs[4]).unwrap()["next_offset"],
        6
    );
    assert_eq!(
        serde_json::from_str::<Value>(&outputs[5]).unwrap()["noted"],
        true
    );
}

#[tokio::test]
async fn invalid_arguments_and_identity_overrides_never_send_requests() {
    let server = Server::new(vec![]);
    let tools = server.client().tools();
    for args in [
        "{",
        "[]",
        "true",
        "\"text\"",
        "{}",
        r#"{"query":false}"#,
        r#"{"query":"q","top_k":true}"#,
        r#"{"query":"q","top_k":1.5}"#,
        r#"{"query":"q","top_k":0}"#,
        r#"{"query":"q","top_k":21}"#,
    ] {
        assert!(
            matches!(
                tools.execute("loom_recall", &args).await,
                Err(Error::Input(_))
            ),
            "{args}"
        );
    }
    for key in [
        "org",
        "namespace",
        "agent",
        "user_id",
        "session_id",
        "run_id",
        "unknown",
    ] {
        assert!(matches!(
            tools
                .execute("loom_ask", &json!({"query":"q",key:"other"}))
                .await,
            Err(Error::Input(_))
        ));
    }
    for args in [
        json!({"memory_key":"k","value":" "}),
        json!({"memory_key":"k","value":"v","files":[1]}),
        json!({"memory_key":"k","value":"v","memory_type":"other"}),
    ] {
        assert!(matches!(
            tools.execute("loom_remember", &args).await,
            Err(Error::Input(_))
        ));
    }
    assert!(tools
        .clone()
        .only(["loom_note"])
        .unwrap()
        .execute("loom_ask", &json!({"query":"q"}))
        .await
        .is_err());
    assert!(tools.execute("loom_unknown", &json!({})).await.is_err());
    // The parked-text tool is not named like the MCP document fetch.
    assert!(matches!(
        tools.execute("loom_fetch", &json!({"blob_key":"log"})).await,
        Err(Error::Input(message)) if message == "unknown or disabled tool loom_fetch"
    ));
    assert!(server.requests.lock().await.try_recv().is_err());
}

#[tokio::test]
async fn recall_returns_working_notes_after_note() {
    let notes = "下一步：核对用户的座位偏好";
    for results in [
        json!([]),
        json!([{"memory_key":"seat","memory_type":"preference","distance":0,
            "content_excerpt":"The user prefers an aisle seat","similarity":1}]),
    ] {
        let server = Server::new(vec![
            response(200, note_receipt(), ""),
            response(
                200,
                json!({"results":results,"embedding_model":"test",
                "scratchpad":notes,"scratchpad_blocks":1}),
                "",
            ),
        ]);
        let tools = Client::builder("org", "ns", "bot")
            .base_url(&server.url)
            .api_key("")
            .user_id("user")
            .session_id("session")
            .build()
            .unwrap()
            .tools();
        tools
            .execute("loom_note", &json!({"addition":notes}))
            .await
            .unwrap();
        let written = server.request().await;
        assert!(written.line.starts_with("POST /v1/working_memory.append "));
        assert_eq!(written.body["addition"], notes);
        let out: Value = serde_json::from_str(
            &tools
                .execute("loom_recall", &json!({"query":"seat preference"}))
                .await
                .unwrap(),
        )
        .unwrap();
        let read = server.request().await;
        assert!(read.line.starts_with("POST /v1/memory.search "));
        for key in ["org", "namespace", "agent", "user_id", "session_id"] {
            assert_eq!(read.body[key], written.body[key], "{key}");
        }
        assert_eq!(out["scratchpad"], notes);
        assert_eq!(out["scratchpad_blocks"], 1);
        assert_eq!(
            out["memories"].as_array().unwrap().len(),
            results.as_array().unwrap().len()
        );
    }
}

#[cfg(feature = "blocking")]
#[test]
fn blocking_recall_returns_working_notes_after_note() {
    let notes = "Check the seat preference";
    let server = Server::new(vec![
        response(200, note_receipt(), ""),
        response(
            200,
            json!({"results":[],"embedding_model":"test",
            "scratchpad":notes,"scratchpad_blocks":1}),
            "",
        ),
    ]);
    let tools = clickhouse_loom::blocking::Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("")
        .user_id("user")
        .session_id("session")
        .build()
        .unwrap()
        .tools();
    tools
        .execute("loom_note", &json!({"addition":notes}))
        .unwrap();
    let out: Value = serde_json::from_str(
        &tools
            .execute("loom_recall", &json!({"query":"seat preference"}))
            .unwrap(),
    )
    .unwrap();
    assert_eq!(out["scratchpad"], notes);
    assert_eq!(out["scratchpad_blocks"], 1);
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap();
    let written = runtime.block_on(server.request());
    let read = runtime.block_on(server.request());
    for key in ["org", "namespace", "agent", "user_id", "session_id"] {
        assert_eq!(read.body[key], written.body[key], "{key}");
    }
}

#[tokio::test]
async fn recall_working_notes_respect_the_result_budget() {
    for notes in ["完整笔记".to_owned(), "笔".repeat(1000)] {
        let server = Server::new(vec![response(
            200,
            json!({"results":[{
            "memory_key":"large","memory_type":"semantic","distance":0,
            "content_excerpt":"x".repeat(1000),"similarity":1}],
            "embedding_model":"test","scratchpad":notes,"scratchpad_blocks":1}),
            "",
        )]);
        let text = server
            .client()
            .tools()
            .max_result_chars(220)
            .unwrap()
            .execute("loom_recall", &json!({"query":"q"}))
            .await
            .unwrap();
        assert!(text.chars().count() <= 220);
        let out: Value = serde_json::from_str(&text).unwrap();
        if notes.chars().count() < 220 {
            assert_eq!(out["scratchpad"], notes);
            assert_eq!(out["scratchpad_blocks"], 1);
            assert_eq!(out["memories"], json!([]));
            assert_eq!(out["omitted"], 1);
        } else {
            assert_eq!(
                out,
                json!({"insufficient":true,"metadata_omitted":true,
                "reason":"max_result_chars"})
            );
        }
    }
}

#[tokio::test]
async fn recall_keeps_provenance_and_undecided_labels() {
    let hit = json!({"memory_key":"k", "memory_type":"semantic","distance":0,"content_excerpt":"whole content", "similarity":1,
        "namespace":"ns", "version":VERSION, "verified":false,"source_class":"external",
        "code_state":"stale", "below_threshold":true, "governed":true,
        "stage":"undecided", "said_by":"user", "event":{"ref":"repo#1","kind":"pr","state":"merged",
            "at":"2026-01-01T00:00:00Z","cue":"confirm","writer":"robot"},
        "parent_memory_key":"parent", "derived_from":["source"],"body_truncated":true,"next":"fetch full body"});
    let mut decided = hit.clone();
    decided["stage"] = json!("decided");
    let server = Server::new(vec![response(
        200,
        json!({"results":[hit.clone(),decided],"embedding_model":"test",
        "abstain":true,"abstain_code":"weak","retrieval_confidence":0.3,
        "pending_extraction":1,"degraded":["partial"],"next_page":"page"}),
        "",
    )]);
    let out: Value = serde_json::from_str(
        &server
            .client()
            .tools()
            .execute("loom_recall", &json!({"query":"q"}))
            .await
            .unwrap(),
    )
    .unwrap();
    assert_eq!(out["abstain"], true);
    assert_eq!(out["pending_extraction"], 1);
    assert_eq!(out["degraded"], json!(["partial"]));
    assert_eq!(out["next_page"], "page");
    for key in [
        "namespace",
        "version",
        "verified",
        "source_class",
        "code_state",
        "below_threshold",
        "governed",
        "stage",
        "said_by",
        "event",
        "parent_memory_key",
        "derived_from",
        "body_truncated",
        "next",
    ] {
        assert_eq!(out["memories"][0][key], hit[key], "{key}");
    }
    assert!(out["memories"][1].get("stage").is_none());
    assert!(out["memories"][1].get("said_by").is_none());
}

#[tokio::test]
async fn recall_budget_drops_whole_lowest_ranked_memories() {
    let small = json!({"memory_key":"first","memory_type":"semantic","distance":0,"content_excerpt":"中文完整内容","similarity":1,"version":VERSION});
    let huge = json!({"memory_key":"last","memory_type":"semantic","distance":0.5,"content_excerpt":"x".repeat(1000),"similarity":0.5});
    let server = Server::new(vec![response(
        200,
        json!({"results":[small,huge],"embedding_model":"test","abstain":false}),
        "",
    )]);
    let text = server
        .client()
        .tools()
        .max_result_chars(220)
        .unwrap()
        .execute("loom_recall", &json!({"query":"q"}))
        .await
        .unwrap();
    assert!(text.chars().count() <= 220);
    let out: Value = serde_json::from_str(&text).unwrap();
    assert_eq!(out["omitted"], 1);
    assert_eq!(out["memories"].as_array().unwrap().len(), 1);
    assert_eq!(out["memories"][0]["content"], "中文完整内容");
    assert_eq!(out["memories"][0]["version"], VERSION);
}

#[tokio::test]
async fn oversized_results_report_insufficiency_without_cutting_evidence() {
    let server = Server::new(vec![
        response(
            200,
            json!({"results":[],"embedding_model":"test","abstain_reason":"x".repeat(1000)}),
            "",
        ),
        response(
            200,
            json!({"memory_id":"m","version":1,"conflict_verdict":"x".repeat(1000)}),
            "",
        ),
        response(
            200,
            json!({"answer":"x".repeat(1000),"memory_keys":["key"]}),
            "",
        ),
        response(200, offload_receipt(&"x".repeat(1000)), ""),
        response(
            200,
            json!({"found":true,"blob_key":"blob","content":"x".repeat(1000),"next_offset":12}),
            "",
        ),
    ]);
    let tools = server.client().tools().max_result_chars(100).unwrap();
    for (name, args) in [
        ("loom_recall", json!({"query":"q"})),
        ("loom_remember", json!({"memory_key":"k","value":"v"})),
        ("loom_ask", json!({"query":"q"})),
        ("loom_offload", json!({"content":"c","summary":"s"})),
        ("loom_read_parked", json!({"blob_key":"blob"})),
    ] {
        let text = tools.execute(name, &args).await.unwrap();
        assert!(text.chars().count() <= 100);
        assert_eq!(
            serde_json::from_str::<Value>(&text).unwrap(),
            json!({"insufficient":true,"metadata_omitted":true,"reason":"max_result_chars"})
        );
    }
}

#[tokio::test]
async fn remember_receipts_do_not_claim_noops_or_dry_runs_were_stored() {
    let replies = [
        json!({"memory_id":"m","version":1,"noop":true}),
        json!({"memory_id":"m","version":1,"dry_run":true}),
        json!({"memory_id":"","version":0}),
    ];
    let server = Server::new(replies.into_iter().map(|r| response(200, r, "")).collect());
    let tools = server.client().tools();
    for _ in 0..3 {
        let out: Value = serde_json::from_str(
            &tools
                .execute(
                    "loom_remember",
                    &json!({"memory_key":"requested","value":"v"}),
                )
                .await
                .unwrap(),
        )
        .unwrap();
        assert_eq!(out["stored"], false);
        assert_eq!(out["memory_key"], "requested");
    }
}

#[tokio::test]
async fn optional_numbers_accept_whole_quoted_values_and_reject_ranges() {
    let server = Server::new(
        (0..4)
            .map(|_| response(200, json!({"found":false,"blob_key":"blob"}), ""))
            .collect(),
    );
    let tools = server.client().tools();
    for offset in [json!(0), json!(5.0), json!("5"), json!(" 5.0 ")] {
        let out = tools
            .execute(
                "loom_read_parked",
                &json!({"blob_key":"blob","offset":offset,"limit":null,"pattern":""}),
            )
            .await
            .unwrap();
        assert!(out.contains("expired or never stored"));
        let body = server.request().await.body;
        assert!(body["offset"].is_i64());
        assert!(body.get("limit").is_none());
        assert!(body.get("pattern").is_none());
    }
    for args in [
        json!({"blob_key":"blob","offset":-1}),
        json!({"blob_key":"blob","limit":0}),
        json!({"blob_key":"blob","offset":"NaN"}),
        json!({"blob_key":"blob","offset":1e30}),
        json!({"blob_key":"blob","pattern":false}),
    ] {
        assert!(tools.execute("loom_read_parked", &args).await.is_err());
    }
}

#[tokio::test]
async fn server_errors_retain_classification() {
    let server = Server::new(vec![response(
        403,
        json!({"detail":{"code":"AUTH_INSUFFICIENT","message":"reader only"}}),
        "",
    )]);
    let error = server
        .client()
        .tools()
        .execute("loom_note", &json!({"addition":"note"}))
        .await
        .unwrap_err();
    assert!(matches!(error,Error::Api(ref e) if e.kind() == ErrorKind::Auth));
}

#[cfg(feature = "blocking")]
#[test]
fn blocking_tools_reuse_execution_and_identity() {
    let server = Server::new(vec![response(200, note_receipt(), "")]);
    let client = clickhouse_loom::blocking::Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("")
        .user_id("user")
        .session_id("session")
        .build()
        .unwrap();
    let tools = client
        .tools()
        .only(["loom_note"])
        .unwrap()
        .max_result_chars(200)
        .unwrap();
    assert_eq!(tools.definitions(ToolFormat::OpenAi).len(), 1);
    assert!(!tools.has("loom_ask"));
    let out: Value = serde_json::from_str(
        &tools
            .execute("loom_note", &r#"{"addition":"note"}"#)
            .unwrap(),
    )
    .unwrap();
    assert_eq!(out["version"], VERSION);
    let sent = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap()
        .block_on(server.request());
    assert_eq!(sent.body["user_id"], "user");
    assert_eq!(sent.body["session_id"], "session");
}
