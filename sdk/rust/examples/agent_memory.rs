//! Remember travel preferences, recall, and ask for a grounded answer.
mod common;

use clickhouse_loom::{
    CallOptions, Error, MemorySetInput, ProbeRequest, SearchRequest, ToolFormat,
};
use common::{require, Args, Result};
use serde_json::{json, Value};

async fn run() -> Result<()> {
    if Args::parse(
        "agent_memory: configure LOOM_BASE_URL, LOOM_API_KEY, LOOM_ORG and optional LOOM_NAMESPACE",
        &[],
    )?
    .is_none()
    {
        return Ok(());
    }
    let bot = common::demo_client("travel-assistant", "u-42").await?;
    let probe = bot
        .probe(ProbeRequest::new().ops(["memory.set", "memory.search", "memory.ask"]))
        .await?;
    println!(
        "probe: build={} ok={} unknown_to_sdk={}",
        probe.build_commit,
        probe.ok,
        probe.unknown_to_sdk.len(),
    );
    if !probe.ok {
        println!(
            "missing operations: {:?}; missing fields: {:?}",
            probe.missing_ops, probe.missing_fields,
        );
    }
    let prefix = format!("example/travel/{}", uuid::Uuid::new_v4());
    let mut task = bot
        .start_run("Choose a seat and meal from the user's travel preferences")
        .await?;
    let bound = task.client().clone();
    let tools = bound.tools().only(["loom_ask"])?;
    println!(
        "model tools: {}",
        json!(tools.definitions(ToolFormat::OpenAi))
    );
    let facts = [
        (
            "seat_pref",
            "The user prefers an aisle seat on flights over three hours.",
        ),
        (
            "meal_pref",
            "The user asked for a vegetarian meal on their last two bookings.",
        ),
        (
            "airline_status",
            "The user holds gold status with Lufthansa.",
        ),
    ];
    let mut owned = Vec::new();
    let result: Result<()> = async {
        for (name, value) in facts {
            let key = format!("{prefix}/{name}");
            common::write_owned(
                &bound,
                MemorySetInput::new(&key, value).tags(["travel"]),
                &mut owned,
            ).await?;
        }
        let recall = bound.search(
            SearchRequest::new("what seat should I book for a long flight?")
                .user_id("u-42")
                .agent_id("travel-assistant")
                .namespace_scope("this")
                .top_k(3),
        ).await?;
        for hit in &recall.results {
            println!("recall: {} {}", hit.similarity, hit.content_excerpt);
        }
        let arguments = json!({"query": "Which seat and meal should I request for the user's flight to Tokyo?"});
        let answer: Value = serde_json::from_str(&tools.execute("loom_ask", &arguments.to_string()).await?)?;
        let mut final_response = answer["answer"].as_str().unwrap_or_default().to_owned();
        println!("ask: {answer}");
        if answer["abstain"] == false {
            for name in ["seat_pref", "meal_pref"] {
                let key = format!("{prefix}/{name}");
                let preference = bound.get(&key).await?;
                require(preference.found, "The travel preference was not found")?;
                let text = preference.value.as_str().ok_or("The travel preference is not text")?;
                final_response.push_str(&format!("\nPreference checked: {text}"));
                task.used([key])?;
            }
        }
        let completed = task.complete(&final_response).await?;
        println!("run: {}", completed.result.data.run_id);
        let miss = bot.get(&format!("{prefix}/never_written")).await?;
        require(!miss.found, "The missing key was found")?;
        let unknown = bot.call::<Value>("memory.no_such_op", &json!({}), CallOptions::default()).await;
        require(matches!(unknown, Err(ref error) if matches!(&error.error, Error::Api(api) if api.status == 404)), "An unknown operation did not return HTTP 404")?;
        println!("unknown operation: HTTP 404");
        Ok(())
    }.await;
    if result.is_err() && task.state() == clickhouse_loom::RunState::Active {
        if let Err(error) = task.fail().await {
            eprintln!("run completion: {error}");
        }
    }
    let cleanup = common::cleanup_memories(&bot, &owned).await;
    result?;
    cleanup
}

#[tokio::main]
async fn main() {
    common::finish(run().await);
}
