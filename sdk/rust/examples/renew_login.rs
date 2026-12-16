use clickhouse_loom::{Client, StoredLogin};

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let profile = std::env::args().nth(1).unwrap_or_else(|| "default".into());
    let namespace = required_namespace(std::env::var("LOOM_NAMESPACE").ok())?;
    let found = read_preference(StoredLogin::profile(profile)?, namespace).await?;
    println!("found: {found}");
    Ok(())
}

fn required_namespace(namespace: Option<String>) -> Result<String, &'static str> {
    namespace
        .filter(|value| !value.trim().is_empty())
        .ok_or("set LOOM_NAMESPACE to a namespace your login can access")
}

async fn read_preference(
    login: StoredLogin,
    namespace: String,
) -> Result<bool, Box<dyn std::error::Error>> {
    let client = Client::builder("", namespace, "profile-example")
        .credential_provider(login)
        .build()?;
    let memory = client.get("preference").await?;
    Ok(memory.found)
}

#[cfg(test)]
#[path = "../tests/renew_login_example/mod.rs"]
mod tests;
