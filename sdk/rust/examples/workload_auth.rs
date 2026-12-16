use clickhouse_loom::Client;

// Set LOOM_BASE_URL, LOOM_CLIENT_ID, and a workload proof source before running.
// GitHub Actions also needs LOOM_WORKLOAD_AUDIENCE and id-token: write permission.
#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let org = std::env::var("LOOM_ORG")?;
    let namespace = std::env::var("LOOM_NAMESPACE")?;
    let client = Client::builder(org, namespace, "workload-example").build()?;
    let memory = client.get("build-policy").await?;
    println!("found: {}", memory.found);
    Ok(())
}
