//! Requests to the routes the server serves outside the op registry.

use std::{
    fmt,
    time::{Duration, Instant},
};

use bytes::Bytes;
pub use reqwest::Method;
use reqwest::{header::HeaderMap, header::CONTENT_TYPE};
use serde::{de::DeserializeOwned, Serialize};
use serde_json::Value;

use crate::client::{pacing_delay, request_id, send};
use crate::session_protection::{decode_answer, Unchecked};
use crate::{ApiError, CallFailure, CallMetadata, CallOptions, CallResult, Client, Error};

/// The route that serves a stored document's own bytes.
const DOCUMENT_PATH: &str = "/v1/knowledge.download";

#[derive(Clone, Debug)]
enum Body {
    Empty,
    Json(Value),
    Raw { content_type: String, bytes: Bytes },
    Unencodable(String),
}

/// A request to a route the op registry does not hold, such as `/v1/whoami`
/// or `/v1/knowledge.upload`.
///
/// The body and query go out as given: no org, namespace, agent or consumer is
/// added.
#[derive(Clone)]
#[non_exhaustive]
pub struct RouteRequest {
    method: Method,
    path: String,
    query: Vec<(String, String)>,
    body: Body,
}

/// A route may carry a secret in its query or body, so neither is printed.
impl fmt::Debug for RouteRequest {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let body = match &self.body {
            Body::Empty => "none".to_owned(),
            Body::Json(value) => format!("json {} bytes", value.to_string().len()),
            Body::Raw {
                content_type,
                bytes,
            } => {
                format!("{content_type} {} bytes", bytes.len())
            }
            Body::Unencodable(_) => "unencodable".to_owned(),
        };
        f.debug_struct("RouteRequest")
            .field("method", &self.method)
            .field("path", &self.path.split(['?', '#']).next().unwrap_or(""))
            .field("query", &self.query.len())
            .field("body", &body)
            .finish_non_exhaustive()
    }
}

impl RouteRequest {
    /// `path` is a path on the server the client is bound to, starting with `/`.
    pub fn new(method: Method, path: impl Into<String>) -> Self {
        Self {
            method,
            path: path.into(),
            query: Vec::new(),
            body: Body::Empty,
        }
    }

    pub fn get(path: impl Into<String>) -> Self {
        Self::new(Method::GET, path)
    }

    pub fn post(path: impl Into<String>) -> Self {
        Self::new(Method::POST, path)
    }

    pub fn delete(path: impl Into<String>) -> Self {
        Self::new(Method::DELETE, path)
    }

    /// Send a JSON body. A body that cannot be encoded fails the request
    /// with `Error::Input`.
    pub fn json(mut self, body: &impl Serialize) -> Self {
        self.body = match serde_json::to_value(body) {
            Ok(value) => Body::Json(value),
            Err(error) => Body::Unencodable(error.to_string()),
        };
        self
    }

    /// Add one query parameter, after those already set.
    pub fn query(mut self, name: impl Into<String>, value: impl Into<String>) -> Self {
        self.query.push((name.into(), value.into()));
        self
    }

    /// Send raw bytes with their media type.
    pub fn bytes(mut self, content_type: impl Into<String>, bytes: Vec<u8>) -> Self {
        self.body = Body::Raw {
            content_type: content_type.into(),
            bytes: Bytes::from(bytes),
        };
        self
    }
}

/// The complete answer of a route outside the op registry.
#[derive(Clone, Debug)]
#[non_exhaustive]
pub struct RouteResponse {
    pub status: u16,
    pub headers: HeaderMap,
    pub bytes: Vec<u8>,
}

impl Client {
    /// Send a request to a route outside the op registry and read its whole
    /// response. A status below 400 is a response; any other is `Error::Api`.
    ///
    /// Only `CallOptions::timeout` and `CallOptions::request_id` apply. The
    /// SDK resends on a 429 after the server's hint and within the client's
    /// pacing budget. A provider can replace a rejected token once; a changed
    /// token retries the 401. An unchanged token or a second rejection stops
    /// authentication retries. A refused HTTP/2 stream returns a transport
    /// error without a retry. For a method that can write, a 5xx without
    /// an explicit retry flag or a code proving the handler did not run
    /// is reported as nonretryable: the server may already have applied it.
    pub async fn request(&self, request: RouteRequest) -> Result<RouteResponse, Error> {
        self.request_with_options(request, CallOptions::default())
            .await
            .map(|result| result.data)
            .map_err(|failure| failure.error)
    }

    /// Request with per-request controls and final-attempt metadata.
    pub async fn request_with_options(
        &self,
        request: RouteRequest,
        options: CallOptions,
    ) -> Result<CallResult<RouteResponse>, CallFailure> {
        self.route_response(request, options, false).await
    }

    /// Read a route's whole answer. `decoded` says the caller decodes the body as
    /// JSON. A client with a session protection store checks the body first: always
    /// when the caller decodes it, the media type names JSON or the document route
    /// answered anything but 200; never for a document the route served with 200,
    /// which carries no mark; and an event stream read whole is refused.
    async fn route_response(
        &self,
        request: RouteRequest,
        options: CallOptions,
        decoded: bool,
    ) -> Result<CallResult<RouteResponse>, CallFailure> {
        let route = request
            .path
            .split(['?', '#'])
            .next()
            .unwrap_or_default()
            .to_owned();
        let document = route == DOCUMENT_PATH;
        let CallResult {
            data: (response, _permit),
            metadata,
        } = self
            .open_route(request, options, HeaderMap::new(), None, None)
            .await?;
        let status = response.status().as_u16();
        let headers = response.headers().clone();
        let withheld = |error, metadata: CallMetadata| {
            log::error!(target: "clickhouse_loom", "{route} session_protection status={status} attempts={} rid={}", metadata.attempts, metadata.request_id);
            CallFailure {
                error,
                metadata: Some(Box::new(metadata)),
            }
        };
        // From the head until the body is in hand, a dropped request marks the store.
        let mut unchecked = Unchecked::armed(self.protection.as_ref());
        let read = response.bytes().await;
        unchecked.disarm();
        let bytes = match read {
            Ok(bytes) => bytes.to_vec(),
            Err(error) => {
                return Err(match self.unobserved().await {
                    Some(error) => withheld(error, metadata),
                    None => CallFailure {
                        error: Error::Transport(error.without_url()),
                        metadata: Some(Box::new(metadata)),
                    },
                });
            }
        };
        if let Some(protection) = &self.protection {
            let media_type = headers
                .get(CONTENT_TYPE)
                .map(|value| String::from_utf8_lossy(value.as_bytes()).into_owned())
                .unwrap_or_default();
            let media_type = media_type
                .split(';')
                .next()
                .unwrap_or_default()
                .trim()
                .to_ascii_lowercase();
            let checked = if document && status == 200 {
                Ok(())
            } else if media_type == "text/event-stream" {
                Err(protection.refuse().await)
            } else if decoded || document || media_type.contains("json") {
                protection.observe(status, &bytes).await
            } else {
                Ok(())
            };
            if let Err(error) = checked {
                return Err(withheld(error, metadata));
            }
        }
        Ok(CallResult {
            data: RouteResponse {
                status,
                headers,
                bytes,
            },
            metadata,
        })
    }

    pub(crate) async fn open_route(
        &self,
        request: RouteRequest,
        options: CallOptions,
        headers: HeaderMap,
        stream_limit: Option<usize>,
        deadline: Option<tokio::time::Instant>,
    ) -> Result<CallResult<(reqwest::Response, Option<crate::run::RunPermit>)>, CallFailure> {
        let permit = self.run_permit()?;
        options.validate(false)?;
        let RouteRequest {
            method,
            path,
            query,
            body,
        } = request;
        let not_a_path = || Error::Input("not a path on this server".into());
        // The credential goes to this server only. A second leading slash, or
        // its backslash form, names another authority.
        if !path.starts_with('/') || path.starts_with("//") {
            return Err(not_a_path().into());
        }
        let relative = &path[1..];
        let first_segment = relative.split(['/', '\\', '?', '#']).next().unwrap_or("");
        // A leading dot segment keeps a colon in the first segment from naming a scheme.
        let resolved = if first_segment.contains(':') {
            self.base_url.join(&format!(".{path}"))
        } else {
            self.base_url.join(relative)
        }
        .map_err(|_| not_a_path())?;
        if resolved.origin() != self.base_url.origin() {
            return Err(not_a_path().into());
        }
        let mut url = resolved;
        if !query.is_empty() {
            url.query_pairs_mut().extend_pairs(query);
        }
        // Logs name the path on the wire, never a query carried in the path.
        let route = url.path().to_owned();
        let request_id = options.request_id.unwrap_or_else(request_id);
        let started = Instant::now();
        let mut attempts = 0_u64;
        let mut paced = Duration::ZERO;
        let mut refreshed = false;
        let mut replacement = None;
        let mut last_metadata = None;
        loop {
            let builder = self
                .http
                .request(method.clone(), url.clone())
                .headers(headers.clone());
            let builder = match &body {
                Body::Empty => builder,
                Body::Json(value) => builder.json(value),
                Body::Raw {
                    content_type,
                    bytes,
                } => builder
                    .header(CONTENT_TYPE, content_type)
                    .body(bytes.clone()),
                Body::Unencodable(reason) => {
                    return Err(
                        Error::Input(format!("cannot encode request body: {reason}")).into(),
                    );
                }
            };
            let token = match replacement.take() {
                Some(token) => token,
                None => before_deadline(self.auth.token(), deadline)
                    .await
                    .map_err(|error| CallFailure {
                        error,
                        metadata: last_metadata.take(),
                    })?,
            };
            // Every route request counts as session content, on every attempt.
            if let Err(error) = self.automatic_allowed(true).await {
                return Err(CallFailure {
                    error,
                    metadata: last_metadata.take(),
                });
            }
            let request = if stream_limit.is_some() {
                self.identified_untimed(builder, &request_id, &token)
            } else {
                self.identified(builder, &request_id, options.timeout, &token)
            };
            attempts += 1;
            let mut metadata = CallMetadata::new(&request_id, attempts);
            log::debug!(target: "clickhouse_loom", "{route} attempt={attempts} rid={request_id}");
            let transport = |error: reqwest::Error, metadata: CallMetadata| {
                log::error!(target: "clickhouse_loom", "{route} failed status=0 elapsed_ms={} attempts={attempts} rid={request_id}", started.elapsed().as_millis());
                CallFailure {
                    error: Error::Transport(error.without_url()),
                    metadata: Some(Box::new(metadata)),
                }
            };
            let response_started = tokio::time::Instant::now();
            let sent = if stream_limit.is_some() {
                tokio::time::timeout(
                    remaining(self.timeout, deadline),
                    send(request, &mut metadata),
                )
                .await
                .map_err(|_| CallFailure {
                    error: Error::Timeout,
                    metadata: Some(Box::new(metadata.clone())),
                })?
            } else {
                send(request, &mut metadata).await
            };
            let (status, headers, mut response) =
                sent.map_err(|error| transport(error, metadata.clone()))?;
            if status.as_u16() == 401 {
                self.auth.reject(&token);
            }
            if status.as_u16() < 400 {
                log::info!(target: "clickhouse_loom", "{route} status={} elapsed_ms={} attempts={attempts} rid={request_id}", status.as_u16(), started.elapsed().as_millis());
                return Ok(CallResult {
                    data: (response, permit),
                    metadata,
                });
            }
            // While the refusal's body is read, a dropped request marks the store.
            let mut unchecked = Unchecked::armed(self.protection.as_ref());
            let body = async {
                Ok::<_, CallFailure>(if let Some(limit) = stream_limit {
                    // Headers and the entire error body share one response budget.
                    tokio::time::timeout(
                        remaining(
                            self.timeout.saturating_sub(response_started.elapsed()),
                            deadline,
                        ),
                        async {
                            let mut bytes = Vec::new();
                            loop {
                                let chunk = response
                                    .chunk()
                                    .await
                                    .map_err(|error| transport(error, metadata.clone()))?;
                                let Some(chunk) = chunk else { break };
                                if chunk.len() > limit.saturating_sub(bytes.len()) {
                                    return Err(CallFailure {
                                        error: Error::Stream(
                                            crate::AssistantStreamError::BodyLimit,
                                        ),
                                        metadata: Some(Box::new(metadata.clone())),
                                    });
                                }
                                bytes.extend_from_slice(&chunk);
                            }
                            Ok(bytes)
                        },
                    )
                    .await
                    .map_err(|_| CallFailure {
                        error: Error::Timeout,
                        metadata: Some(Box::new(metadata.clone())),
                    })??
                } else {
                    response
                        .bytes()
                        .await
                        .map_err(|error| transport(error, metadata.clone()))?
                        .to_vec()
                })
            }
            .await;
            unchecked.disarm();
            // Checked before the body is read as an error or the request is resent.
            let withheld = match &body {
                Ok(bytes) => self.observed(status.as_u16(), bytes).await.err(),
                Err(_) => self.unobserved().await,
            };
            if let Some(error) = withheld {
                log::error!(target: "clickhouse_loom", "{route} session_protection status={} attempts={attempts} rid={request_id}", status.as_u16());
                return Err(CallFailure {
                    error,
                    metadata: Some(Box::new(metadata)),
                });
            }
            let bytes = body?;
            if status.as_u16() == 401 && !refreshed {
                refreshed = true;
                match before_deadline(self.auth.refresh(&token), deadline).await {
                    Ok(Some(token)) => {
                        replacement = Some(token);
                        last_metadata = Some(Box::new(metadata));
                        continue;
                    }
                    Ok(None) => {}
                    Err(error) => {
                        return Err(CallFailure {
                            error,
                            metadata: Some(Box::new(metadata)),
                        })
                    }
                }
            }
            let mut error = ApiError::from_response(status.as_u16(), &headers, &bytes);
            error.request_id.get_or_insert_with(|| request_id.clone());
            if status.as_u16() == 429 && self.pacing {
                let delay = pacing_delay(
                    error.retry_after_s,
                    self.ratelimit_max_wait.saturating_sub(paced),
                );
                if !delay.is_zero() {
                    log::warn!(target: "clickhouse_loom", "{route} status=429 wait_ms={} attempts={attempts} rid={request_id}", delay.as_millis());
                    before_deadline(
                        async {
                            tokio::time::sleep(delay).await;
                            Ok(())
                        },
                        deadline,
                    )
                    .await
                    .map_err(|error| CallFailure {
                        error,
                        metadata: Some(Box::new(metadata.clone())),
                    })?;
                    paced += delay;
                    last_metadata = Some(Box::new(metadata));
                    continue;
                }
            }
            error.mark_maybe_applied(method.is_safe());
            log::error!(target: "clickhouse_loom", "{route} failed status={} elapsed_ms={} attempts={attempts} rid={request_id}", status.as_u16(), started.elapsed().as_millis());
            return Err(CallFailure {
                error: Error::Api(Box::new(error)),
                metadata: Some(Box::new(metadata)),
            });
        }
    }

    /// [`Client::request`], decoding the JSON body of a 2xx answer as `T`. An
    /// empty body decodes as an empty object. Any other status is `Error::Api`:
    /// a redirect is not followed and is the error an op call makes of one.
    pub async fn request_json<T: DeserializeOwned>(
        &self,
        request: RouteRequest,
    ) -> Result<T, Error> {
        self.request_json_with_options(request, CallOptions::default())
            .await
            .map(|result| result.data)
            .map_err(|failure| failure.error)
    }

    /// `request_json` with per-request controls and final-attempt metadata.
    pub async fn request_json_with_options<T: DeserializeOwned>(
        &self,
        request: RouteRequest,
        options: CallOptions,
    ) -> Result<CallResult<T>, CallFailure> {
        let client = self.admitted_client()?;
        let route = request
            .path
            .split(['?', '#'])
            .next()
            .unwrap_or_default()
            .to_owned();
        let CallResult { data, metadata } =
            answered_2xx(&route, client.route_response(request, options, true).await?)?;
        let source = if data.bytes.is_empty() {
            &b"{}"[..]
        } else {
            &data.bytes[..]
        };
        match decode_answer(source) {
            Ok(data) => Ok(CallResult { data, metadata }),
            Err(source) => {
                log::error!(target: "clickhouse_loom", "{route} invalid_response status={} attempts={} rid={}", data.status, metadata.attempts, metadata.request_id);
                Err(CallFailure {
                    error: Error::Protocol {
                        status: data.status,
                        source,
                    },
                    metadata: Some(Box::new(metadata)),
                })
            }
        }
    }
}

/// A route's answer when its status is 2xx. Any other status is the `Error::Api`
/// an op call makes of it, which for a redirect holds the fixed message, and the
/// failure keeps the answer's metadata. The error holds the request id the answer
/// echoed, else the sent one, and the failure is logged under `route`.
pub(crate) fn answered_2xx(
    route: &str,
    result: CallResult<RouteResponse>,
) -> Result<CallResult<RouteResponse>, CallFailure> {
    if (200..300).contains(&result.data.status) {
        return Ok(result);
    }
    log::error!(target: "clickhouse_loom", "{route} failed status={} attempts={} rid={}", result.data.status, result.metadata.attempts, result.metadata.request_id);
    let mut error =
        ApiError::from_response(result.data.status, &result.data.headers, &result.data.bytes);
    error
        .request_id
        .get_or_insert_with(|| result.metadata.sent_request_id.clone());
    Err(CallFailure {
        error: Error::Api(Box::new(error)),
        metadata: Some(Box::new(result.metadata)),
    })
}

fn remaining(timeout: Duration, deadline: Option<tokio::time::Instant>) -> Duration {
    deadline.map_or(timeout, |deadline| {
        timeout.min(deadline.saturating_duration_since(tokio::time::Instant::now()))
    })
}

async fn before_deadline<T>(
    future: impl std::future::Future<Output = Result<T, Error>>,
    deadline: Option<tokio::time::Instant>,
) -> Result<T, Error> {
    if let Some(deadline) = deadline {
        tokio::time::timeout_at(deadline, future)
            .await
            .map_err(|_| Error::Timeout)?
    } else {
        future.await
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn raw_body_clones_share_the_owned_payload_with_http_attempts() {
        for size in [1024, 262144] {
            let data = vec![0xa5; size];
            let original = data.as_ptr();
            let request =
                RouteRequest::post("/v1/knowledge.upload").bytes("application/octet-stream", data);
            let replay = request.clone();
            let Body::Raw { bytes, .. } = &request.body else {
                panic!("expected a binary body");
            };
            let Body::Raw {
                bytes: replay_bytes,
                ..
            } = &replay.body
            else {
                panic!("expected a replayable binary body");
            };
            assert_eq!(bytes.as_ptr(), original);
            assert_eq!(replay_bytes.as_ptr(), original);
            let attempt: reqwest::Body = bytes.clone().into();
            let attempt_bytes = attempt.as_bytes().unwrap();
            assert_eq!(attempt_bytes.as_ptr(), original);
            assert_eq!(attempt_bytes, &bytes[..]);
            drop(replay);
            drop(request);
            assert_eq!(attempt_bytes.len(), size);
            assert!(attempt_bytes.iter().all(|byte| *byte == 0xa5));
        }
    }

    #[test]
    fn route_request_keeps_what_it_was_given() {
        let request = RouteRequest::post("/v1/knowledge.upload")
            .query("filename", "guide notes.pdf")
            .query("sha256", "abc")
            .bytes("application/pdf", b"%PDF-1.7".to_vec());
        assert_eq!(request.method, Method::POST);
        assert_eq!(request.path, "/v1/knowledge.upload");
        assert_eq!(
            request.query,
            [
                ("filename".to_owned(), "guide notes.pdf".to_owned()),
                ("sha256".to_owned(), "abc".to_owned())
            ]
        );
        assert!(matches!(request.body, Body::Raw { .. }));
        assert_eq!(RouteRequest::get("/v1/whoami").method, Method::GET);
        assert_eq!(RouteRequest::delete("/mcp").method, Method::DELETE);
    }

    #[test]
    fn debug_output_omits_the_query_and_the_body() {
        let request = RouteRequest::post("/v1/me/service_accounts.create?token=sk-1")
            .query("secret", "s3cret")
            .json(&serde_json::json!({"password": "hunter2"}));
        let printed = format!("{request:?}");
        assert!(
            printed.contains("/v1/me/service_accounts.create"),
            "{printed}"
        );
        for secret in ["sk-1", "s3cret", "hunter2", "?"] {
            assert!(!printed.contains(secret), "{printed}");
        }
    }
}
