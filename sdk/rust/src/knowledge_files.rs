//! Whole-file uploads, downloads and ingestion using the existing wire operations.

use std::{
    collections::HashMap,
    fmt,
    path::{Path, PathBuf},
    time::{Duration, Instant},
};

use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};

use crate::{
    ApiError, CallFailure, CallOptions, CallResult, Client, Error, Integer, KnowledgeIngestInput,
    KnowledgeIngestOptions, KnowledgeIngestOutput, KnowledgeIngestStatusInput,
    KnowledgeIngestStatusOutput, RouteRequest,
};

/// The upload route's complete response. The upload expires if it is not ingested.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[non_exhaustive]
pub struct KnowledgeUploadOutput {
    pub upload_id: String,
    pub namespace: String,
    pub sha256: String,
    pub size: Integer,
    pub filename: String,
    pub format: String,
    pub expires_at: String,
}

/// A format hint sent in the query, separate from the binary HTTP media type.
#[derive(Clone, Debug, Default)]
#[non_exhaustive]
pub struct KnowledgeUploadOptions {
    pub content_type: String,
}

impl KnowledgeUploadOptions {
    pub fn content_type(mut self, content_type: impl Into<String>) -> Self {
        self.content_type = content_type.into();
        self
    }
}

/// Waiting checks status before its time limit and sleeps the full poll interval.
#[derive(Clone, Debug)]
#[non_exhaustive]
pub struct IngestWaitOptions {
    pub timeout: Duration,
    pub poll_interval: Duration,
}

impl Default for IngestWaitOptions {
    fn default() -> Self {
        Self {
            timeout: Duration::from_secs(600),
            poll_interval: Duration::from_secs(1),
        }
    }
}

impl IngestWaitOptions {
    pub fn timeout(mut self, timeout: Duration) -> Self {
        self.timeout = timeout;
        self
    }

    pub fn poll_interval(mut self, poll_interval: Duration) -> Self {
        self.poll_interval = poll_interval;
        self
    }
}

/// Business parameters for a file ingestion. `timeout` applies only after submission.
#[derive(Clone, Debug)]
#[non_exhaustive]
pub struct FileIngestOptions {
    pub source_uri: Option<String>,
    pub title: Option<String>,
    pub description: String,
    pub tags: Vec<String>,
    pub metadata: HashMap<String, Value>,
    /// An https link to where the document came from, stored and never fetched.
    ///
    /// A server that does not know one of the three source fields serves the ingest
    /// and names it in the `metadata.ignored_args` that
    /// `knowledge_start_file_ingest_with_options` returns.
    /// `knowledge_ingest_file_with_options` returns the metadata of its last status
    /// read, which does not hold the submission's notes.
    pub source_link: Option<String>,
    /// When the source last changed, ISO 8601 with an offset.
    pub source_modified_at: Option<String>,
    /// `derived`, `external` or `imported` when the content is not the writer's own.
    pub source_class: Option<String>,
    pub expected_revision: Option<Integer>,
    pub allow_partial: bool,
    pub options: KnowledgeIngestOptions,
    pub timeout: Duration,
}

impl Default for FileIngestOptions {
    fn default() -> Self {
        Self {
            source_uri: None,
            title: None,
            description: String::new(),
            tags: Vec::new(),
            metadata: HashMap::new(),
            source_link: None,
            source_modified_at: None,
            source_class: None,
            expected_revision: None,
            allow_partial: false,
            options: KnowledgeIngestOptions::default(),
            timeout: Duration::from_secs(600),
        }
    }
}

impl FileIngestOptions {
    pub fn source_uri(mut self, source_uri: impl Into<String>) -> Self {
        self.source_uri = Some(source_uri.into());
        self
    }

    pub fn title(mut self, title: impl Into<String>) -> Self {
        self.title = Some(title.into());
        self
    }

    pub fn description(mut self, description: impl Into<String>) -> Self {
        self.description = description.into();
        self
    }

    pub fn tags(mut self, tags: impl IntoIterator<Item = impl Into<String>>) -> Self {
        self.tags = tags.into_iter().map(Into::into).collect();
        self
    }

    pub fn metadata(mut self, metadata: HashMap<String, Value>) -> Self {
        self.metadata = metadata;
        self
    }

    pub fn source_link(mut self, source_link: impl Into<String>) -> Self {
        self.source_link = Some(source_link.into());
        self
    }

    pub fn source_modified_at(mut self, source_modified_at: impl Into<String>) -> Self {
        self.source_modified_at = Some(source_modified_at.into());
        self
    }

    pub fn source_class(mut self, source_class: impl Into<String>) -> Self {
        self.source_class = Some(source_class.into());
        self
    }

    pub fn expected_revision(mut self, expected_revision: impl Into<Integer>) -> Self {
        self.expected_revision = Some(expected_revision.into());
        self
    }

    pub fn allow_partial(mut self, allow_partial: bool) -> Self {
        self.allow_partial = allow_partial;
        self
    }

    pub fn options(mut self, options: KnowledgeIngestOptions) -> Self {
        self.options = options;
        self
    }

    pub fn timeout(mut self, timeout: Duration) -> Self {
        self.timeout = timeout;
        self
    }

    fn validate(&self) -> Result<(), Error> {
        if self
            .expected_revision
            .as_ref()
            .is_some_and(|revision| revision.to_string().starts_with('-'))
        {
            return Err(Error::Input(
                "expected_revision must not be negative".into(),
            ));
        }
        Ok(())
    }

    fn request(&self, upload_id: &str, source_uri: String, title: String) -> KnowledgeIngestInput {
        let mut request = KnowledgeIngestInput::new(source_uri)
            .upload_id(upload_id)
            .title(title)
            .description(self.description.clone())
            .tags(self.tags.clone())
            .metadata(self.metadata.clone())
            .allow_partial(self.allow_partial)
            .options(self.options.clone());
        if let Some(link) = &self.source_link {
            request = request.source_link(link.clone());
        }
        if let Some(modified_at) = &self.source_modified_at {
            request = request.source_modified_at(modified_at.clone());
        }
        if let Some(class) = &self.source_class {
            request = request.source_class(class.clone());
        }
        if let Some(revision) = &self.expected_revision {
            request = request.expected_revision(revision.clone());
        }
        request
    }
}

/// Information already obtained when an ingestion call failed.
///
/// A saved request does not prove submission was unapplied. Resume a known job
/// by its ID; resubmit only when the original failure permits it, using the same
/// client scope and actor before the upload expires.
#[derive(Clone, Debug)]
#[non_exhaustive]
pub struct IngestContext {
    pub phase: String,
    pub upload: Option<Box<KnowledgeUploadOutput>>,
    pub prepared_ingest: Option<Box<KnowledgeIngestInput>>,
    pub ingestion_id: Option<String>,
    pub last_status: Option<Box<KnowledgeIngestStatusOutput>>,
}

impl IngestContext {
    fn new(phase: &str) -> Self {
        Self {
            phase: phase.into(),
            upload: None,
            prepared_ingest: None,
            ingestion_id: None,
            last_status: None,
        }
    }

    fn fail(&self, mut failure: CallFailure) -> CallFailure {
        // Keep one wrapper when file ingestion adds its upload and submission.
        let source = match failure.error {
            Error::Ingest { source, .. } => source,
            error => Box::new(error),
        };
        failure.error = Error::Ingest {
            context: Box::new(self.clone()),
            source,
        };
        failure
    }
}

impl fmt::Display for IngestContext {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "file ingestion during {}", self.phase)?;
        if let Some(id) = &self.ingestion_id {
            write!(f, " (job {id})")?;
        }
        Ok(())
    }
}

fn utf8(path: &Path) -> Result<&str, Error> {
    path.to_str()
        .ok_or_else(|| Error::Input("file path must be valid UTF-8".into()))
}

fn filename(path: &Path) -> Result<String, Error> {
    path.file_name()
        .and_then(|name| name.to_str())
        .map(str::to_owned)
        .ok_or_else(|| Error::Input("file path must have a UTF-8 filename".into()))
}

fn prepare(
    path: PathBuf,
    source_uri: Option<String>,
    title: Option<String>,
) -> Result<(PathBuf, String, String), Error> {
    utf8(&path)?;
    let stem = path
        .file_stem()
        .and_then(|stem| stem.to_str())
        .ok_or_else(|| Error::Input("file path must have a UTF-8 stem".into()))?;
    let title = title.unwrap_or_else(|| stem.to_owned());
    // Non-strict URI resolution must not discard a failed traversal.
    std::fs::metadata(&path).map_err(Error::FileIo)?;
    let resolved = crate::knowledge_path::resolve(&path).map_err(Error::FileIo)?;
    let source_uri = match source_uri {
        Some(uri) if !uri.is_empty() => uri,
        _ => format!("file://{}", utf8(&resolved)?),
    };
    Ok((resolved, source_uri, title))
}

impl Client {
    /// Upload exact bytes. This does not create a document or an ingestion job.
    pub async fn knowledge_upload(
        &self,
        data: Vec<u8>,
        filename: impl Into<String>,
    ) -> Result<KnowledgeUploadOutput, Error> {
        self.knowledge_upload_with_options(data, filename, KnowledgeUploadOptions::default())
            .await
            .map(|result| result.data)
            .map_err(|failure| failure.error)
    }

    /// Upload with a format hint and final HTTP attempt metadata.
    pub async fn knowledge_upload_with_options(
        &self,
        data: Vec<u8>,
        filename: impl Into<String>,
        options: KnowledgeUploadOptions,
    ) -> Result<CallResult<KnowledgeUploadOutput>, CallFailure> {
        let client = self.admitted_client()?;
        let permit = client.run_permit()?;
        let (org, namespace) = self.file_scope()?;
        let filename = filename.into();
        let lease = permit.clone();
        let (data, sha256) = tokio::task::spawn_blocking(move || {
            let _lease = lease;
            let sha256 = format!("{:x}", Sha256::digest(&data));
            (data, sha256)
        })
        .await
        .map_err(Error::FileTask)?;
        client
            .request_json_with_options(
                RouteRequest::post("/v1/knowledge.upload")
                    .query("org", org)
                    .query("namespace", namespace)
                    .query("filename", filename)
                    .query("content_type", options.content_type)
                    .query("sha256", sha256)
                    .bytes("application/octet-stream", data),
                CallOptions::default(),
            )
            .await
    }

    /// Download the stored original, or the server's Markdown for a text document.
    pub async fn knowledge_download(&self, source_uri: &str) -> Result<Vec<u8>, Error> {
        self.knowledge_download_with_options(source_uri, CallOptions::default())
            .await
            .map(|result| result.data)
            .map_err(|failure| failure.error)
    }

    /// Download with route-supported timeout/request ID controls and metadata.
    pub async fn knowledge_download_with_options(
        &self,
        source_uri: &str,
        options: CallOptions,
    ) -> Result<CallResult<Vec<u8>>, CallFailure> {
        if options.retry.is_some() || options.idempotency_key.is_some() {
            return Err(Error::Input(
                "file download supports only timeout and request_id call options".into(),
            )
            .into());
        }
        let (org, namespace) = self.file_scope()?;
        let result = self
            .request_with_options(
                RouteRequest::get("/v1/knowledge.download")
                    .query("org", org)
                    .query("namespace", namespace)
                    .query("source_uri", source_uri),
                options,
            )
            .await?;
        if !(200..300).contains(&result.data.status) {
            return Err(CallFailure {
                error: Error::Api(Box::new(ApiError::from_response(
                    result.data.status,
                    &result.data.headers,
                    &result.data.bytes,
                ))),
                metadata: Some(Box::new(result.metadata)),
            });
        }
        Ok(CallResult {
            data: result.data.bytes,
            metadata: result.metadata,
        })
    }

    /// Upload, submit and wait. Inspect the returned state and retrieval status.
    pub async fn knowledge_ingest_file(
        &self,
        path: impl AsRef<Path>,
    ) -> Result<KnowledgeIngestStatusOutput, Error> {
        self.knowledge_ingest_file_with_options(path, FileIngestOptions::default())
            .await
            .map(|result| result.data)
            .map_err(|failure| failure.error)
    }

    /// File ingestion with business parameters and the last status attempt's metadata.
    pub async fn knowledge_ingest_file_with_options(
        &self,
        path: impl AsRef<Path>,
        options: FileIngestOptions,
    ) -> Result<CallResult<KnowledgeIngestStatusOutput>, CallFailure> {
        let client = self.admitted_client()?;
        let (job, mut context) = client
            .start_file(path.as_ref().to_owned(), &options)
            .await?;
        context.phase = "wait".into();
        match client
            .knowledge_wait_for_ingest_with_options(
                &job.data.ingestion_id,
                IngestWaitOptions::default().timeout(options.timeout),
            )
            .await
        {
            Ok(result) => Ok(result),
            Err(failure) => {
                if let Some(wait) = failure.error.ingest_context() {
                    context.last_status = wait.last_status.clone();
                }
                Err(context.fail(failure))
            }
        }
    }

    /// Upload and submit without waiting, so the application can save the job ID.
    pub async fn knowledge_start_file_ingest(
        &self,
        path: impl AsRef<Path>,
    ) -> Result<KnowledgeIngestOutput, Error> {
        self.knowledge_start_file_ingest_with_options(path, FileIngestOptions::default())
            .await
            .map(|result| result.data)
            .map_err(|failure| failure.error)
    }

    /// Submit with business parameters and the submission attempt's metadata.
    pub async fn knowledge_start_file_ingest_with_options(
        &self,
        path: impl AsRef<Path>,
        options: FileIngestOptions,
    ) -> Result<CallResult<KnowledgeIngestOutput>, CallFailure> {
        let client = self.admitted_client()?;
        client
            .start_file(path.as_ref().to_owned(), &options)
            .await
            .map(|(job, _)| job)
    }

    async fn start_file(
        &self,
        path: PathBuf,
        options: &FileIngestOptions,
    ) -> Result<(CallResult<KnowledgeIngestOutput>, IngestContext), CallFailure> {
        let permit = self.run_permit()?;
        let mut context = IngestContext::new("prepare");
        let checked = (|| {
            options.validate()?;
            self.file_scope()?;
            utf8(&path)?;
            filename(&path)
        })();
        let filename = checked.map_err(|error| context.fail(error.into()))?;
        let source_uri = options.source_uri.clone();
        let title = options.title.clone();
        let lease = permit.clone();
        let (read_path, source_uri, title) = tokio::task::spawn_blocking(move || {
            let _lease = lease;
            prepare(path, source_uri, title)
        })
        .await
        .map_err(Error::FileTask)
        .and_then(|result| result)
        .map_err(|error| context.fail(error.into()))?;
        context.phase = "read_file".into();
        let lease = permit.clone();
        let data = tokio::task::spawn_blocking(move || {
            let _lease = lease;
            std::fs::read(read_path)
        })
        .await
        .map_err(Error::FileTask)
        .and_then(|result| result.map_err(Error::FileIo))
        .map_err(|error| context.fail(error.into()))?;
        context.phase = "upload".into();
        let upload = self
            .knowledge_upload_with_options(data, filename, KnowledgeUploadOptions::default())
            .await
            .map_err(|failure| context.fail(failure))?;
        let request = options.request(&upload.data.upload_id, source_uri, title);
        context.upload = Some(Box::new(upload.data));
        context.prepared_ingest = Some(Box::new(request.clone()));
        context.phase = "submit".into();
        let job = self
            .knowledge_ingest_with_options(request, CallOptions::default())
            .await
            .map_err(|failure| context.fail(failure))?;
        context.ingestion_id = Some(job.data.ingestion_id.clone());
        Ok((job, context))
    }

    /// Wait for a visible job to finish. Failed and cancelled jobs are returned as data.
    pub async fn knowledge_wait_for_ingest(
        &self,
        ingestion_id: &str,
    ) -> Result<KnowledgeIngestStatusOutput, Error> {
        self.knowledge_wait_for_ingest_with_options(ingestion_id, IngestWaitOptions::default())
            .await
            .map(|result| result.data)
            .map_err(|failure| failure.error)
    }

    /// Wait with a time limit and poll interval. The limit does not interrupt HTTP attempts.
    pub async fn knowledge_wait_for_ingest_with_options(
        &self,
        ingestion_id: &str,
        options: IngestWaitOptions,
    ) -> Result<CallResult<KnowledgeIngestStatusOutput>, CallFailure> {
        let client = self.admitted_client()?;
        let mut context = IngestContext::new("wait");
        context.ingestion_id = Some(ingestion_id.to_owned());
        if options.poll_interval.is_zero() {
            return Err(context.fail(Error::Input("poll_interval must be positive".into()).into()));
        }
        let start = Instant::now();
        loop {
            let result = client
                .knowledge_ingest_status_with_options(
                    KnowledgeIngestStatusInput::new(ingestion_id),
                    CallOptions::default(),
                )
                .await
                .map_err(|failure| context.fail(failure))?;
            if !result.data.found
                || matches!(
                    result.data.state.as_str(),
                    "ready" | "partial" | "failed" | "cancelled"
                )
            {
                return Ok(result);
            }
            context.last_status = Some(Box::new(result.data));
            if start.elapsed() >= options.timeout {
                return Err(context.fail(CallFailure {
                    error: Error::Timeout,
                    metadata: Some(Box::new(result.metadata)),
                }));
            }
            tokio::time::sleep(options.poll_interval).await;
        }
    }
}
