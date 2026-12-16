use std::io::{self, Write};

use clickhouse_loom::{blocking::Client, AssistantEvent};

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let client = Client::builder("", "", "assistant-demo").build()?;
    for event in client.assistant().stream("When are deploys frozen?")? {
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
