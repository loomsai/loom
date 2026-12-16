use clickhouse_loom::{Client, FileIngestOptions, IngestWaitOptions, KnowledgeIngestOutput};
use std::{
    env,
    error::Error,
    fs::{File, OpenOptions},
    io::{self, Write},
    path::Path,
    time::Duration,
};

fn reserve_id(path: &Path) -> io::Result<File> {
    OpenOptions::new().write(true).create_new(true).open(path)
}

fn save_id(saved: &mut File, id: &str) -> io::Result<()> {
    writeln!(saved, "{id}")
}

async fn submit_and_save(
    client: &Client,
    input: &Path,
    destination: &Path,
) -> Result<KnowledgeIngestOutput, Box<dyn Error>> {
    let mut saved = reserve_id(destination)?;
    let job = match client
        .knowledge_start_file_ingest_with_options(
            input,
            FileIngestOptions::default().tags(["example"]),
        )
        .await
    {
        Ok(result) => result.data,
        Err(failure) => {
            if failure
                .error
                .ingest_context()
                .is_some_and(|context| context.phase != "submit")
            {
                drop(saved);
                std::fs::remove_file(destination)?;
            }
            return Err(failure.into());
        }
    };
    save_id(&mut saved, &job.ingestion_id).map_err(|error| {
        format!(
            "job {} started; cannot save its ID: {error}",
            job.ingestion_id
        )
    })?;
    Ok(job)
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn Error>> {
    let path = env::args().nth(1).ok_or("usage: ingest_file <path>")?;
    let client = Client::builder(
        env::var("LOOM_ORG")?,
        env::var("LOOM_NAMESPACE")?,
        "file-example",
    )
    .base_url(env::var("LOOM_BASE_URL").unwrap_or_else(|_| "http://localhost:7777".into()))
    .api_key(env::var("LOOM_TOKEN").unwrap_or_default())
    .build()?;
    let job = submit_and_save(&client, Path::new(&path), Path::new("ingestion-id.txt")).await?;
    let status = client
        .knowledge_wait_for_ingest_with_options(
            &job.ingestion_id,
            IngestWaitOptions::default().timeout(Duration::from_secs(120)),
        )
        .await?
        .data;
    if !status.found
        || !matches!(status.state.as_str(), "ready" | "partial")
        || status.retrieval != "ready"
    {
        return Err(format!(
            "ingestion {}: {} ({})",
            job.ingestion_id, status.state, status.error_message
        )
        .into());
    }
    let bytes = client.knowledge_download(&job.source_uri).await?;
    println!(
        "{}: {} bytes, revision {:?}",
        job.source_uri,
        bytes.len(),
        status.revision
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn saving_a_job_id_never_overwrites_the_input_or_an_earlier_id() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("ingestion-id.txt");
        std::fs::write(&path, b"original file").unwrap();
        assert_eq!(
            reserve_id(&path).unwrap_err().kind(),
            io::ErrorKind::AlreadyExists
        );
        assert_eq!(std::fs::read(&path).unwrap(), b"original file");
        let new_path = dir.path().join("new-id.txt");
        let mut saved = reserve_id(&new_path).unwrap();
        save_id(&mut saved, "job").unwrap();
        assert_eq!(std::fs::read(new_path).unwrap(), b"job\n");
    }

    #[tokio::test]
    async fn missing_input_can_retry_without_an_empty_reservation_or_http_request() {
        let dir = tempfile::tempdir().unwrap();
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let client = Client::builder("org", "ns", "example")
            .base_url(format!("http://{}", listener.local_addr().unwrap()))
            .build()
            .unwrap();
        let destination = dir.path().join("ingestion-id.txt");
        for _ in 0..2 {
            assert!(
                submit_and_save(&client, &dir.path().join("missing.pdf"), &destination)
                    .await
                    .is_err()
            );
            assert!(!destination.exists());
        }
        std::fs::write(&destination, b"existing-job\n").unwrap();
        let input = dir.path().join("notes.pdf");
        std::fs::write(&input, b"content").unwrap();
        assert!(submit_and_save(&client, &input, &destination)
            .await
            .is_err());
        assert_eq!(std::fs::read(&destination).unwrap(), b"existing-job\n");
        assert!(
            tokio::time::timeout(Duration::from_millis(20), listener.accept())
                .await
                .is_err()
        );
    }
}
