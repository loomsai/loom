use std::io::{self, Write};

use clickhouse_loom::{AssistantEvent, Client};

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let client = Client::builder("", "", "assistant-demo").build()?;
    let mut stream = client
        .assistant()
        .stream("When are deploys frozen?")
        .await?;
    while let Some(event) = stream.next().await {
        match event? {
            AssistantEvent::Mirrored => {
                println!("This answer is private to the protected session.")
            }
            AssistantEvent::Text(text) => {
                print!("{text}");
                io::stdout().flush()?;
            }
            AssistantEvent::Answer(answer) => {
                println!(
                    "\n{} citations, {} tokens",
                    answer.citations.len(),
                    answer.completion_tokens
                );
            }
            _ => {}
        }
    }
    Ok(())
}
