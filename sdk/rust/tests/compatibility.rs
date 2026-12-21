use clickhouse_loom::{
    ChainNodeDirection, ChainSuggestionWhat, Client, DeleteResponse, GetResponse,
    GuidanceFreshnessUpstream, KindAssessmentOutcome, KindAssessmentSource, KindState,
    KindStateKind, KnowledgeSearchHitAuthority, KnowledgeSearchHitMatchedByItem,
    KnowledgeSearchOutput, MemoryChainOutput, MemorySearchHit, SearchHit, SearchRequest,
    SearchResponse, SetAsideReason, SetRequest, SetResponse, SettledNote, SettledNoteChange,
    UpstreamCauseKind, UpstreamCauseReason, UpstreamChange, UpstreamChangeChange, UpstreamFlag,
    UpstreamFlagChange, UseGuidanceReasonsItem, WorklistEntry, WorklistEntryDependentKind,
    WorklistEntryDependentState,
};
use serde_json::{json, Value};

// Public fields and method results remain usable by callers of the memory facade.
#[allow(dead_code)]
async fn memory_facade_types(client: &Client) -> Result<(), clickhouse_loom::Error> {
    let mut request = SetRequest::new("key", "fact");
    request.memory_type = Some("semantic".to_owned());
    request.tags = Some(vec!["tag".to_owned()]);
    request.ttl_seconds = Some(300_i64);
    request.confidence = Some(0.5_f64);
    request.if_match_sha256 = Some("hash".to_owned());
    let _: SetResponse = client.set(request).await?;
    let memory: GetResponse = client.get("key").await?;
    let _: Option<bool> = memory.pinned;
    let _: Option<u64> = memory.version;
    let _: Option<String> = memory.memory_type;
    let _: Option<f64> = memory.confidence;
    let mut request = SearchRequest::new("fact");
    request.top_k = Some(10_u32);
    request.search_mode = Some("lexical".to_owned());
    request.namespace_scope = Some("this".to_owned());
    request.agent_id = Some("*".to_owned());
    request.memory_type = Some("semantic".to_owned());
    request.tags = Some(vec![]);
    request.user_id = Some("reader".to_owned());
    request.session_id = Some("session".to_owned());
    let response: SearchResponse = client.search(request).await?;
    for hit in response.results {
        let _: Option<u64> = hit.version;
        let _: Option<String> = hit.namespace;
        let _: Option<Vec<String>> = hit.tags;
        let _: Option<u64> = hit.reinforcement_count;
        let _: Option<u64> = hit.used_count;
        let _: Option<u64> = hit.used_cited_count;
        let _: Option<u64> = hit.harm_count;
        let _: Option<u64> = hit.evidence_count;
        let _: Option<u64> = hit.acted_count;
        let _: Option<bool> = hit.pinned;
        let _: Option<bool> = hit.governed;
        let _: Option<bool> = hit.below_threshold;
    }
    let _: DeleteResponse = client.delete("key").await?;
    Ok(())
}

#[test]
fn memory_facade_preserves_missing_null_and_unknown_response_fields() {
    for extra in [json!({}), json!({"pinned": null, "version": null})] {
        let mut payload = json!({"found": false});
        payload
            .as_object_mut()
            .unwrap()
            .extend(extra.as_object().unwrap().clone());
        let memory: GetResponse = serde_json::from_value(payload).unwrap();
        assert_eq!(memory.pinned, None);
        assert_eq!(memory.version, None);
        assert_eq!(memory.value, Value::Null);
    }
    let memory: GetResponse =
        serde_json::from_value(json!({"found": true, "pinned": false, "future": []})).unwrap();
    assert_eq!(memory.pinned, Some(false));
    for extra in [
        json!({}),
        json!({"version": null, "namespace": null}),
        json!({"version": u64::MAX, "namespace": ""}),
    ] {
        let mut payload = json!({
            "memory_key": "key", "memory_type": "semantic",
            "content_excerpt": "fact", "distance": 0.1, "similarity": 0.9
        });
        payload
            .as_object_mut()
            .unwrap()
            .extend(extra.as_object().unwrap().clone());
        let hit: SearchHit = serde_json::from_value(payload).unwrap();
        assert_eq!(hit.version, extra.get("version").and_then(Value::as_u64));
        assert_eq!(
            hit.namespace.as_deref(),
            extra.get("namespace").and_then(Value::as_str)
        );
        assert_eq!(hit.source, "fact");
    }
    // The original facade does not require the full wire model's embedding_model.
    let search: SearchResponse = serde_json::from_value(json!({"results": []})).unwrap();
    assert_eq!(search.retrieval_risk, "");
    assert_eq!(search.term_leg, "");
    assert_eq!(search.candidates_total, 0);
}

#[test]
fn memory_facade_serializes_public_fields_without_changing_wire_values() {
    let mut write = SetRequest::new("key", json!({"number": u64::MAX}));
    write.ttl_seconds = Some(0);
    write.confidence = Some(0.0);
    write.tags = Some(vec![]);
    assert_eq!(
        serde_json::to_value(write).unwrap(),
        json!({
            "memory_key": "key", "value": {"number": u64::MAX},
            "ttl_seconds": 0, "confidence": 0.0, "tags": []
        })
    );
    let mut search = SearchRequest::new("query");
    search.agent_id = Some("reader".to_owned());
    assert_eq!(
        serde_json::to_value(search).unwrap(),
        json!({"query": "query", "agent": "reader"})
    );
}

// A search hit a memory it rests on changed under, as the server serves it: the reason
// and the freshness state read as typed values, and a reason a newer server adds reads as
// `Unknown` instead of failing the response.
#[test]
fn a_flagged_search_hit_reads_its_upstream_reason() {
    let hit: Value = serde_json::from_str(
        r#"{
            "memory_key": "decisions/ledger-locking",
            "memory_type": "semantic",
            "content_excerpt": "\"Ledger writers take a row lock before each balance update\" (#decisions/ledger-locking)",
            "distance": 0.41974109411239624,
            "similarity": 0.5802589058876038,
            "rank_score": 1.1099999982118607,
            "temporal_anchor": "",
            "temporal_confidence": 0.0,
            "valid_at": "",
            "via_path": [],
            "entities": [],
            "agent": "a",
            "user_id": "-",
            "source": "fact",
            "parent_memory_key": "",
            "status": "active",
            "version": 1797236157937863000,
            "version_text": "1797236157937863000",
            "created_at": "2026-12-14 08:15:57",
            "namespace": "team",
            "code_state": "",
            "code_changed_since": "",
            "code_rev": "",
            "code_moved": [],
            "body_truncated": false,
            "next": "",
            "source_resource_id": "",
            "source_class": "asserted",
            "verified": false,
            "use_guidance": {
                "next_step": "recheck_source",
                "reasons": [
                    "upstream_recheck_needed",
                    "no_attestation",
                    "source_asserted",
                    "dispute_unknown"
                ],
                "source_class": "asserted",
                "lifecycle": {
                    "status": "active",
                    "procedure_status": "not_applicable",
                    "review_requirement": "none"
                },
                "review": "none",
                "freshness": {
                    "source": "not_applicable",
                    "code": "not_applicable",
                    "upstream": "changed"
                },
                "dispute": "unknown"
            },
            "upstream_changed": true,
            "upstream_change": {
                "key": "assumption/pg-row-locks",
                "change": "revised",
                "changed_at": "2026-12-14T08:16:00.254688Z",
                "more": 0
            },
            "explanation": "fact hit from namespace team; similarity=0.58; rank_score=1.11; mode=lexical",
            "session_id": "-",
            "speaker": "",
            "about_other": false,
            "said_by": "",
            "contradicted_by_user": "",
            "stage": "",
            "derived_from": [],
            "score_components": {
                "semantic": 0.5802589058876038,
                "rank_score": 1.1099999982118607,
                "prior_group": 0.07999999821186066,
                "lexical": 1.0,
                "rank_score_raw": 1.0799999982118607,
                "entity_ann_boost": 0.0,
                "asserted": 1.0,
                "asserted_boost_effective": 0.03,
                "upstream_changed_places": 0.0
            }
        }"#,
    )
    .unwrap();
    let parsed: MemorySearchHit = serde_json::from_value(hit.clone()).unwrap();
    assert_eq!(parsed.upstream_changed, Some(true));
    let flag = parsed.upstream_change.expect("upstream change");
    assert_eq!(flag.key, "assumption/pg-row-locks");
    assert_eq!(flag.change, UpstreamFlagChange::Revised);
    let guidance = parsed.use_guidance.expect("use guidance");
    assert_eq!(
        guidance.reasons[0],
        UseGuidanceReasonsItem::UpstreamRecheckNeeded
    );
    assert_eq!(
        guidance.freshness.upstream,
        GuidanceFreshnessUpstream::Changed
    );
    let mut newer = hit;
    newer["use_guidance"]["reasons"][0] = json!("a_reason_this_build_does_not_know");
    let parsed: MemorySearchHit = serde_json::from_value(newer).unwrap();
    assert_eq!(
        parsed.use_guidance.expect("use guidance").reasons[0],
        UseGuidanceReasonsItem::Unknown
    );
}

// An upstream note, a search hit's flag and a settled note, as a newer server serves them:
// a change kind this build does not know reads as `Unknown` instead of failing the answer.
#[test]
fn an_upstream_change_kind_this_build_does_not_know_reads_unknown() {
    let change = json!({
        "key": "hyp/ledger-latency",
        "memory_id": "0b7e5c1e-6c55-4f43-9d1a-8f1f0c6d2a10",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "relation": "depends_on",
        "change": "revised",
        "changed_at": "2026-12-14T08:16:00.254688Z",
        "changed_by": "human:alice",
        "successor": null,
        "since": "2026-12-03T09:00:00Z",
        "also_settles_other_writers": 0,
        "keep_call": {
            "op": "memory.link",
            "arguments": {
                "namespace": "team",
                "from_key": "decisions/ledger",
                "to_key": "hyp/ledger-latency",
                "relation": "depends_on",
                "reaffirm": true
            }
        }
    });
    let flag = json!({
        "key": "hyp/ledger-latency",
        "change": "revised",
        "changed_at": "2026-12-14T08:16:00.254688Z",
        "more": 0
    });
    let settled = json!({
        "upstream_key": "hyp/ledger-latency",
        "relation": "depends_on",
        "change": "revised",
        "changed_at": "2026-12-14T08:16:00.254688Z",
        "rows": [{"memory_id": "r-1", "agent": "a", "user_id": "-", "session_id": "-"}]
    });
    let parsed: UpstreamChange = serde_json::from_value(change.clone()).unwrap();
    assert_eq!(parsed.change, UpstreamChangeChange::Revised);
    let with = |kind: &str, mut value: Value| {
        value["change"] = json!(kind);
        value
    };
    let parsed: UpstreamChange = serde_json::from_value(with("refuted", change.clone())).unwrap();
    assert_eq!(parsed.change, UpstreamChangeChange::Refuted);
    let parsed: UpstreamFlag = serde_json::from_value(with("set_aside", flag.clone())).unwrap();
    assert_eq!(parsed.change, UpstreamFlagChange::SetAside);
    let parsed: SettledNote = serde_json::from_value(with("refuted", settled.clone())).unwrap();
    assert_eq!(parsed.change, SettledNoteChange::Refuted);
    // What a restore answers for a row set aside for its premise.
    let parsed: SettledNote = serde_json::from_value(with("reinstated", settled.clone())).unwrap();
    assert_eq!(parsed.change, SettledNoteChange::Reinstated);
    let unknown = "a_change_this_build_does_not_know";
    let parsed: UpstreamChange = serde_json::from_value(with(unknown, change.clone())).unwrap();
    assert_eq!(parsed.change, UpstreamChangeChange::Unknown);
    assert_eq!(parsed.key, "hyp/ledger-latency");
    let parsed: UpstreamFlag = serde_json::from_value(with(unknown, flag)).unwrap();
    assert_eq!(parsed.change, UpstreamFlagChange::Unknown);
    let parsed: SettledNote = serde_json::from_value(with(unknown, settled)).unwrap();
    assert_eq!(parsed.change, SettledNoteChange::Unknown);
}

// A worklist entry for a decision set aside under a refuted hypothesis, as the server serves
// it: the change's cause and the resting row's kind and state; a cause kind, set-aside
// reason, kind or state a newer server adds reads as `Unknown` instead of failing.
#[test]
fn an_upstream_cause_and_a_resting_rows_state_read_unknown_values_as_unknown() {
    let entry = json!({
        "kind": "upstream_changed",
        "target_kind": "memory",
        "target_key": "decisions/ledger",
        "agent": "a",
        "ref": "0b7e5c1e-6c55-4f43-9d1a-8f1f0c6d2a11",
        "revision": null,
        "state": "refuted",
        "label": "decisions/ledger",
        "waiting_since": "2026-12-14T08:16:00",
        "user_id": "-",
        "session_id": "-",
        "upstream": {
            "key": "hyp/ledger-latency",
            "memory_id": "0b7e5c1e-6c55-4f43-9d1a-8f1f0c6d2a10",
            "agent": "a",
            "user_id": "-",
            "session_id": "-",
            "relation": "depends_on",
            "change": "refuted",
            "changed_at": "2026-12-14T08:16:00.254688Z",
            "changed_by": "human:alice",
            "cause": {"kind": "experiment", "experiment_key": "exp:latency-run"},
            "since": "2026-12-03T09:00:00Z"
        },
        "upstream_changed_rows": 1,
        "upstream_dependents_flagged": 1,
        "dependent_kind": "decision",
        "dependent_state": "set_aside"
    });
    let parsed: WorklistEntry = serde_json::from_value(entry.clone()).unwrap();
    assert_eq!(
        parsed.dependent_kind,
        Some(WorklistEntryDependentKind::Decision)
    );
    assert_eq!(
        parsed.dependent_state,
        Some(WorklistEntryDependentState::SetAside)
    );
    let cause = parsed.upstream.expect("upstream").cause.expect("cause");
    assert_eq!(cause.kind, UpstreamCauseKind::Experiment);
    assert_eq!(cause.experiment_key, "exp:latency-run");
    assert_eq!(cause.reason, None);
    let mut newer = entry;
    newer["dependent_kind"] = json!("a_kind_this_build_does_not_know");
    newer["dependent_state"] = json!("a_state_this_build_does_not_know");
    newer["upstream"]["cause"] =
        json!({"kind": "a_cause_this_build_does_not_know", "reason": "a_reason_too"});
    let parsed: WorklistEntry = serde_json::from_value(newer).unwrap();
    assert_eq!(
        parsed.dependent_kind,
        Some(WorklistEntryDependentKind::Unknown)
    );
    assert_eq!(
        parsed.dependent_state,
        Some(WorklistEntryDependentState::Unknown)
    );
    let cause = parsed.upstream.expect("upstream").cause.expect("cause");
    assert_eq!(cause.kind, UpstreamCauseKind::Unknown);
    assert_eq!(cause.reason, Some(UpstreamCauseReason::Unknown));
}

// A row's kind state as the server serves it, and a kind or set-aside reason a newer server
// adds read as `Unknown` instead of failing the response.
#[test]
fn a_kind_state_reads_an_unknown_kind_and_reason_as_unknown() {
    let state: KindState = serde_json::from_value(json!({
        "kind": "hypothesis",
        "status": "refuted",
        "status_by": "exp:ledger-latency",
        "status_on": "2026-12-14",
        "set_aside": {"reason": "premise", "note": "", "on": "2026-12-15"}
    }))
    .unwrap();
    assert_eq!(state.kind, KindStateKind::Hypothesis);
    assert_eq!(state.status_by, "exp:ledger-latency");
    assert_eq!(
        state.set_aside.expect("set aside").reason,
        SetAsideReason::Premise
    );
    let newer: KindState = serde_json::from_value(json!({
        "kind": "a_kind_this_build_does_not_know",
        "set_aside": {"reason": "a_reason_this_build_does_not_know", "on": "2026-12-15"}
    }))
    .unwrap();
    assert_eq!(newer.kind, KindStateKind::Unknown);
    assert_eq!(newer.status, "");
    assert_eq!(
        newer.set_aside.expect("set aside").reason,
        SetAsideReason::Unknown
    );
}

// A chain as the server serves it, and a node side, assessment source or outcome, or
// suggestion a newer server adds read as `Unknown` instead of failing the response.
#[test]
fn a_chain_reads_an_unknown_side_assessment_and_suggestion_as_unknown() {
    let chain = |side: &str, source: &str, outcome: &str, what: &str| {
        json!({
            "seed": "hyp:ledger-latency",
            "nodes": [{
                "memory_key": "exp:latency-run",
                "hop": 1,
                "direction": side,
                "rows": [{
                    "memory_id": "m1",
                    "agent": "a",
                    "user_id": "-",
                    "session_id": "-",
                    "memory_type": "hypothesis",
                    "assessments": [{
                        "source": source,
                        "memory_key": "exp:latency-run",
                        "relation": "refutes",
                        "outcome": outcome,
                        "by": "alice",
                        "at": "2026-12-14T10:00:00Z"
                    }]
                }]
            }],
            "edges": [],
            "suggested": [{
                "suggestion_id": "s1",
                "what": what,
                "from_key": "exp:latency-run",
                "said_by": "the assistant",
                "sentence": "exp:latency-run is an experiment (suggested, said by the assistant)"
            }]
        })
    };
    let known: MemoryChainOutput =
        serde_json::from_value(chain("why", "experiment", "refuted", "kind")).unwrap();
    let node = &known.nodes[0];
    let assessment = &node.rows[0].assessments[0];
    assert_eq!(node.direction, ChainNodeDirection::Why);
    assert_eq!(assessment.source, KindAssessmentSource::Experiment);
    assert_eq!(assessment.outcome, KindAssessmentOutcome::Refuted);
    assert_eq!(known.suggested[0].what, ChainSuggestionWhat::Kind);
    assert_eq!(known.not_shown.to_string(), "0");
    assert!(!known.cut);
    let newer: MemoryChainOutput = serde_json::from_value(chain(
        "a_side_this_build_does_not_know",
        "a_source_this_build_does_not_know",
        "an_outcome_this_build_does_not_know",
        "a_suggestion_this_build_does_not_know",
    ))
    .unwrap();
    let node = &newer.nodes[0];
    let assessment = &node.rows[0].assessments[0];
    assert_eq!(node.direction, ChainNodeDirection::Unknown);
    assert_eq!(assessment.source, KindAssessmentSource::Unknown);
    assert_eq!(assessment.outcome, KindAssessmentOutcome::Unknown);
    assert_eq!(newer.suggested[0].what, ChainSuggestionWhat::Unknown);
}

// A named live source's outcome, as a newer server serves it: a status this build does not
// know reads as `Unknown` instead of failing the search.
#[test]
fn a_live_source_status_this_build_does_not_know_reads_unknown() {
    use clickhouse_loom::{LiveSourceOutcome, LiveSourceOutcomeStatus};
    let read = |status: &str| -> LiveSourceOutcomeStatus {
        let value = json!({"namespace": "team-docs", "name": "wiki", "status": status});
        let outcome: LiveSourceOutcome = serde_json::from_value(value).unwrap();
        outcome.status
    };
    assert_eq!(read("rate_limited"), LiveSourceOutcomeStatus::RateLimited);
    assert_eq!(read("a_later_status"), LiveSourceOutcomeStatus::Unknown);
}

// A source's budget, as a newer server serves it: a state this build does not know reads as
// `Unknown`, the state the server sends for a budget with nothing recorded.
#[test]
fn a_source_rate_state_this_build_does_not_know_reads_unknown() {
    use clickhouse_loom::{KnowledgeSourceRate, KnowledgeSourceRateState};
    let read = |state: &str| -> KnowledgeSourceRateState {
        let rate: KnowledgeSourceRate = serde_json::from_value(json!({"state": state})).unwrap();
        rate.state
    };
    assert_eq!(read("paused"), KnowledgeSourceRateState::Paused);
    assert_eq!(read("unknown"), KnowledgeSourceRateState::Unknown);
    assert_eq!(read("a_later_state"), KnowledgeSourceRateState::Unknown);
    assert_eq!(
        serde_json::to_value(KnowledgeSourceRateState::Unknown).unwrap(),
        json!("unknown")
    );
}

// The `synced_from` object as a released build types it: its time a string with a default,
// which reads a missing key and fails on null. A copy of the generated struct, so this case
// keeps testing that shape whatever the generator writes now.
#[allow(dead_code)]
#[derive(serde::Deserialize)]
struct ReleasedSyncedFrom {
    #[serde(default)]
    name: String,
    #[serde(default)]
    document_id: String,
    #[serde(default)]
    synced_at: String,
    #[serde(default)]
    uploaded_by: String,
}

#[derive(serde::Deserialize)]
struct ReleasedHit {
    #[serde(default)]
    synced_from: Option<ReleasedSyncedFrom>,
}

#[derive(serde::Deserialize)]
struct ReleasedSearch {
    results: Vec<ReleasedHit>,
}

fn served_search(synced_at: Value, matched_by: Value, authority: &str) -> Value {
    json!({
        "results": [{
            "ref": "doc:0123456789abcdef01234567",
            "created_at": null,
            "authority": authority,
            "evidence": "discovery",
            "matched_by": matched_by,
            "text_range": {"char_start": 0, "char_end": 41, "line_start": 1, "line_end": 1},
            "rerank_score": null,
            "ranked_by": "fusion",
            "next": {
                "op": "knowledge.get",
                "arguments": {"source_uri": "notes/tides.md", "namespace": "team"}
            },
            "source_uri": "notes/tides.md",
            "chunk_idx": 0,
            "content": "The sluice opens two hours before the tide.",
            "tags": [],
            "distance": 0.2,
            "similarity": 0.8,
            "namespace": "team",
            "locator": {
                "authors": [{"name": "Ana", "at": null, "permalink": null}],
                "authors_total": 1
            },
            "synced_from": {
                "name": "notes",
                "kind": "pages",
                "document_id": "page-1",
                "synced_at": synced_at,
                "uploaded_by": ""
            }
        }],
        "embedding_model": "fake"
    })
}

// A search answer with every evidence field, as this build's server serves it: a released
// decoder reads it, its unknown copy time an empty string; the same answer with that time
// null would fail it, which the server never sends. This build reads the fields, and a
// match kind or grade a newer server adds reads as `Unknown`.
#[test]
fn a_released_decoder_reads_a_search_answer_with_evidence_fields() {
    let answer = served_search(json!(""), json!(["words", "meaning"]), "primary");
    let released: ReleasedSearch = serde_json::from_value(answer.clone()).unwrap();
    let synced = released.results[0]
        .synced_from
        .as_ref()
        .expect("synced_from");
    assert_eq!(synced.synced_at, "");
    let null = served_search(Value::Null, json!(["words"]), "primary");
    assert!(serde_json::from_value::<ReleasedSearch>(null).is_err());

    let current: KnowledgeSearchOutput = serde_json::from_value(answer).unwrap();
    let hit = &current.results[0];
    assert_eq!(hit.r#ref, "doc:0123456789abcdef01234567");
    assert_eq!(hit.authority, KnowledgeSearchHitAuthority::Primary);
    assert_eq!(
        hit.matched_by,
        vec![
            KnowledgeSearchHitMatchedByItem::Words,
            KnowledgeSearchHitMatchedByItem::Meaning
        ]
    );
    assert_eq!(
        hit.text_range
            .as_ref()
            .expect("text_range")
            .char_end
            .to_string(),
        "41"
    );
    assert_eq!(hit.next.as_ref().expect("next").op, "knowledge.get");
    let synced = hit.synced_from.as_ref().expect("synced_from");
    assert_eq!(
        (synced.kind.as_str(), synced.synced_at.as_str()),
        ("pages", "")
    );

    let newer = served_search(
        json!(""),
        json!(["a_kind_this_build_does_not_know"]),
        "a_grade",
    );
    let newer: KnowledgeSearchOutput = serde_json::from_value(newer).unwrap();
    assert_eq!(
        newer.results[0].matched_by,
        vec![KnowledgeSearchHitMatchedByItem::Unknown]
    );
    assert_eq!(
        newer.results[0].authority,
        KnowledgeSearchHitAuthority::Unknown
    );
}
