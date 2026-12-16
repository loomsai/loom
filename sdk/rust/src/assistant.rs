//! Assistant generation over the server's SSE route.
//!
//! `sse-core` frames received bytes without a reconnecting transport, so framing
//! cannot replay an accepted generation. Streams share the ordinary HTTP pool.

use std::{
    future::Future,
    pin::Pin,
    sync::Arc,
    task::{Context, Poll},
    time::Duration,
};

use bytes::Bytes;
use futures_core::Stream;
use futures_util::{stream, StreamExt};
use reqwest::header::{HeaderMap, HeaderValue, ACCEPT, CONTENT_TYPE};
use serde::Deserialize;
use serde_json::Value;
use tokio::time::Instant;

use crate::{
    session_protection::{decode_answer, SessionProtection, Unchecked},
    AssistantCitation, AssistantMessage, AssistantMessageRole, CallFailure, CallMetadata,
    CallOptions, CallResult, Client, Error, RouteRequest,
};

/// A terminal framing, completion or resource failure. No generation is resent.
#[derive(Debug, Clone, PartialEq, Eq, derive_more::Display)]
#[non_exhaustive]
pub enum AssistantStreamError {
    #[display("invalid SSE or Assistant payload")]
    Protocol,
    #[display("stream ended without a complete answer")]
    Incomplete,
    #[display("received body exceeds max_stream_bytes")]
    BodyLimit,
    #[display("answer text exceeds max_text_bytes")]
    TextLimit,
    #[display("privacy marker arrived after answer text")]
    LateMirrored,
}

impl std::error::Error for AssistantStreamError {}

/// How far the server verified the answer against stored evidence.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
#[non_exhaustive]
pub enum AssistantSupport {
    Supported,
    Unsupported,
    #[default]
    Unchecked,
    None,
}

/// A tool step reported with the final citations.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[non_exhaustive]
pub struct AssistantStep {
    pub op: String,
    pub text: String,
    pub ok: bool,
}

/// A complete answer, emitted only after the server's completion marker.
#[derive(Debug, Clone, PartialEq, Default)]
#[non_exhaustive]
pub struct AssistantAnswer {
    pub text: String,
    pub run_id: String,
    pub model: String,
    pub mirrored: bool,
    pub citations: Vec<AssistantCitation>,
    pub prompt_tokens: u64,
    pub completion_tokens: u64,
    pub support: AssistantSupport,
    pub unknown_names: Vec<String>,
    pub steps: Vec<AssistantStep>,
    pub steps_cut: bool,
}

/// Text remains partial until an Answer arrives.
#[derive(Debug, Clone, PartialEq)]
#[non_exhaustive]
pub enum AssistantEvent {
    Text(String),
    Answer(AssistantAnswer),
    /// The server has marked this generation private to a protected session.
    /// A client with a session protection store has marked the store before this
    /// event is yielded.
    Mirrored,
}

impl AssistantMessage {
    pub fn user(content: impl Into<String>) -> Self {
        Self::new(AssistantMessageRole::User, content)
    }

    pub fn assistant(content: impl Into<String>) -> Self {
        Self::new(AssistantMessageRole::Assistant, content)
    }
}

/// Per-generation controls. The ordinary client timeout bounds response headers,
/// not the whole streaming body.
#[derive(Debug, Clone)]
#[non_exhaustive]
pub struct AssistantOptions {
    pub history: Vec<AssistantMessage>,
    pub namespace: Option<String>,
    /// Bounds each network read, including heartbeat bytes. Cancelling a pending
    /// next preserves that read and its timer; processing a delivered event does not.
    pub read_timeout: Duration,
    /// Includes authentication and caller processing time.
    pub total_timeout: Option<Duration>,
    pub request_id: Option<String>,
    /// Total received-body budget, including comments and incomplete frames.
    pub max_stream_bytes: usize,
    /// Accumulated answer-text budget in bytes.
    pub max_text_bytes: usize,
}

impl Default for AssistantOptions {
    fn default() -> Self {
        Self {
            history: Vec::new(),
            namespace: None,
            read_timeout: Duration::from_secs(300),
            total_timeout: None,
            request_id: None,
            max_stream_bytes: 16 * 1024 * 1024,
            max_text_bytes: 8 * 1024 * 1024,
        }
    }
}

macro_rules! option {
    ($name:ident, $ty:ty) => {
        pub fn $name(mut self, value: $ty) -> Self {
            self.$name = value;
            self
        }
    };
}

impl AssistantOptions {
    option!(history, Vec<AssistantMessage>);
    option!(read_timeout, Duration);
    option!(max_stream_bytes, usize);
    option!(max_text_bytes, usize);

    pub fn namespace(mut self, value: impl Into<String>) -> Self {
        self.namespace = Some(value.into());
        self
    }

    pub fn request_id(mut self, value: impl Into<String>) -> Self {
        self.request_id = Some(value.into());
        self
    }

    pub fn total_timeout(mut self, value: Duration) -> Self {
        self.total_timeout = Some(value);
        self
    }

    fn validate(&self, question: &str) -> Result<(), Error> {
        if question.trim().is_empty() {
            return Err(Error::Input("question must be nonblank".into()));
        }
        if self
            .namespace
            .as_ref()
            .is_some_and(|ns| ns.trim().is_empty())
        {
            return Err(Error::Input("namespace override must be nonblank".into()));
        }
        if self.read_timeout.is_zero()
            || self.total_timeout.is_some_and(|timeout| timeout.is_zero())
            || self.max_stream_bytes == 0
            || self.max_text_bytes == 0
        {
            return Err(Error::Input(
                "Assistant timeouts and byte limits must be positive".into(),
            ));
        }
        CallOptions {
            request_id: self.request_id.clone(),
            ..Default::default()
        }
        .validate(false)
    }
}

/// Asks the server's Assistant about a namespace.
///
/// `stream` yields text followed by one complete answer. `ask` collects that same
/// stream, retaining final steps and usage. Both use the chat route with
/// `stream=true`; an accepted generation is never resent.
///
/// A borrowed group handle. An opened stream owns its connection.
pub struct Assistant<'a> {
    client: &'a Client,
}

impl Client {
    pub fn assistant(&self) -> Assistant<'_> {
        Assistant { client: self }
    }
}

impl Assistant<'_> {
    pub async fn stream(&self, question: &str) -> Result<AssistantStream, CallFailure> {
        self.stream_with_options(question, AssistantOptions::default())
            .await
    }

    pub async fn stream_with_options(
        &self,
        question: &str,
        options: AssistantOptions,
    ) -> Result<AssistantStream, CallFailure> {
        options.validate(question)?;
        let deadline = options
            .total_timeout
            .map(|duration| {
                Instant::now()
                    .checked_add(duration)
                    .ok_or_else(|| Error::Input("total_timeout is too large".into()))
            })
            .transpose()?;
        let mut headers = HeaderMap::new();
        headers.insert(ACCEPT, HeaderValue::from_static("text/event-stream"));
        let namespace = options
            .namespace
            .as_deref()
            .unwrap_or(self.client.namespace());
        if !namespace.is_empty() {
            headers.insert(
                "x-loom-namespace",
                HeaderValue::from_str(namespace)
                    .map_err(|_| Error::Input("namespace is not a valid HTTP header".into()))?,
            );
        }
        let mut messages = options.history.clone();
        messages.push(AssistantMessage::user(question));
        let request = RouteRequest::post("/v1/assistant/chat/completions")
            .json(&serde_json::json!({"messages": messages, "stream": true}));
        let call = self.client.open_route(
            request,
            CallOptions {
                request_id: options.request_id.clone(),
                ..Default::default()
            },
            headers,
            Some(options.max_stream_bytes),
            deadline,
        );
        let opened = call.await?;
        let CallResult {
            data: (response, permit),
            metadata,
        } = opened;
        let content_type = response
            .headers()
            .get(CONTENT_TYPE)
            .and_then(|header| header.to_str().ok())
            .unwrap_or("");
        let event_stream = response.status().as_u16() == 200
            && content_type
                .split(';')
                .next()
                .unwrap_or("")
                .trim()
                .eq_ignore_ascii_case("text/event-stream");
        if !event_stream {
            // The answer is dropped unread, so a client with a store cannot check it.
            drop(response);
            let error = match self.client.unobserved().await {
                Some(error) => error,
                None => Error::Stream(AssistantStreamError::Protocol),
            };
            return Err(failure(error, &metadata));
        }
        let mut stream = AssistantStream::new(
            response,
            metadata,
            options,
            deadline,
            self.client.protection.clone(),
        );
        stream.run_permit = permit;
        Ok(stream)
    }

    pub async fn ask(&self, question: &str) -> Result<AssistantAnswer, CallFailure> {
        Ok(self
            .ask_with_options(question, AssistantOptions::default())
            .await?
            .data)
    }

    pub async fn ask_with_options(
        &self,
        question: &str,
        options: AssistantOptions,
    ) -> Result<CallResult<AssistantAnswer>, CallFailure> {
        let mut stream = self.stream_with_options(question, options).await?;
        while let Some(event) = stream.next().await {
            if let AssistantEvent::Answer(data) = event? {
                return Ok(CallResult {
                    data,
                    metadata: stream.metadata.clone(),
                });
            }
        }
        Err(failure(
            Error::Stream(AssistantStreamError::Incomplete),
            &stream.metadata,
        ))
    }
}

type ByteStream = Pin<Box<dyn Stream<Item = Result<Bytes, Error>> + Send>>;
type Events = sse_core::SseStream<ByteStream>;
type Output = Pin<Box<dyn Stream<Item = Result<AssistantEvent, CallFailure>> + Send>>;

struct Reading {
    events: Events,
    answer: AssistantAnswer,
    metadata: CallMetadata,
    max_text: usize,
    finished: bool,
    protection: Option<Arc<SessionProtection>>,
    /// Armed until the stream ends where nothing of the answer is left unchecked.
    unchecked: Unchecked,
}

/// What a client with a store reads of the body before the decoder frames it. The
/// decoder reads a byte that is not UTF-8 as U+FFFD and ends without an error when the
/// body stops inside an event; neither may pass as checked.
#[derive(Default)]
struct Scan {
    /// The first bytes of a character the last chunk ended inside.
    partial: Vec<u8>,
    /// The last three bytes read: the whole body while it is shorter.
    tail: Vec<u8>,
}

impl Scan {
    /// Whether the body is UTF-8 up to the end of `chunk`.
    fn read(&mut self, chunk: &[u8]) -> bool {
        let joined;
        let text = if self.partial.is_empty() {
            chunk
        } else {
            joined = [&self.partial[..], chunk].concat();
            self.partial.clear();
            &joined[..]
        };
        if let Err(error) = std::str::from_utf8(text) {
            if error.error_len().is_some() {
                return false;
            }
            self.partial.extend_from_slice(&text[error.valid_up_to()..]);
        }
        self.tail
            .extend_from_slice(&chunk[chunk.len().saturating_sub(3)..]);
        let surplus = self.tail.len().saturating_sub(3);
        self.tail.drain(..surplus);
        true
    }
}

/// Whether a body whose last bytes are `tail` ends between events: at its start or
/// after a blank line, whichever of LF, CRLF and CR ends its lines. `tail` is the
/// whole body while that is shorter than three bytes.
fn ends_between_events(tail: &[u8]) -> bool {
    let before = match tail {
        [] => return true,
        [before @ .., b'\r', b'\n'] | [before @ .., b'\n' | b'\r'] => before,
        _ => return false,
    };
    matches!(before.last(), None | Some(b'\n' | b'\r'))
}

/// The body of a protected stream, read by [`Scan`] on its way to the decoder. A byte
/// that is not UTF-8 and an end inside an event are failures of the body.
fn scanned(bytes: ByteStream) -> ByteStream {
    Box::pin(stream::unfold(
        (bytes, Scan::default(), false),
        |(mut bytes, mut scan, ended)| async move {
            if ended {
                return None;
            }
            let item = match bytes.next().await {
                Some(Ok(chunk)) => match scan.read(&chunk) {
                    true => Ok(chunk),
                    false => Err(AssistantStreamError::Protocol),
                },
                Some(Err(error)) => return Some((Err(error), (bytes, scan, false))),
                None if ends_between_events(&scan.tail) => return None,
                None => Err(AssistantStreamError::Incomplete),
            };
            let ended = item.is_err();
            Some((item.map_err(Error::Stream), (bytes, scan, ended)))
        },
    ))
}

fn failure(error: Error, metadata: &CallMetadata) -> CallFailure {
    CallFailure {
        error,
        metadata: Some(Box::new(metadata.clone())),
    }
}

/// An owned, cancellation-safe stream.
///
/// A valid `[DONE]` marker and nonempty answer id produce one final Answer,
/// without waiting for HTTP EOF. Earlier Text events remain partial on failure.
/// Cancelling a pending next preserves parser state and the in-progress read.
/// Drop closes the body; no background reads run.
///
/// On a client with a session protection store, a stream that is dropped or passes
/// its total deadline before its end, or that the client stops at an event it
/// checked (the text limit, an event of a known kind it cannot read), marks the
/// store: the rest of the answer was not checked.
pub struct AssistantStream {
    inner: Option<Output>,
    run_permit: Option<crate::run::RunPermit>,
    metadata: CallMetadata,
    deadline: Option<Instant>,
    deadline_sleep: Option<Pin<Box<tokio::time::Sleep>>>,
}

impl AssistantStream {
    fn new(
        response: reqwest::Response,
        metadata: CallMetadata,
        options: AssistantOptions,
        deadline: Option<Instant>,
        protection: Option<Arc<SessionProtection>>,
    ) -> Self {
        let read_timeout = options.read_timeout;
        let limit = options.max_stream_bytes;
        let bytes: ByteStream = Box::pin(stream::unfold(
            (response, 0usize),
            move |(mut response, received)| async move {
                let chunk = tokio::time::timeout(read_timeout, response.chunk()).await;
                let result = match chunk {
                    Err(_) => Err(Error::Timeout),
                    Ok(Err(error)) => Err(Error::Transport(error.without_url())),
                    Ok(Ok(None)) => return None,
                    Ok(Ok(Some(chunk))) if chunk.len() > limit.saturating_sub(received) => {
                        Err(Error::Stream(AssistantStreamError::BodyLimit))
                    }
                    Ok(Ok(Some(chunk))) => Ok(chunk),
                };
                let received = received + result.as_ref().map_or(0, Bytes::len);
                Some((result, (response, received)))
            },
        ));
        Self::from_bytes(bytes, metadata, options, deadline, protection)
    }

    fn from_bytes(
        bytes: ByteStream,
        metadata: CallMetadata,
        options: AssistantOptions,
        deadline: Option<Instant>,
        protection: Option<Arc<SessionProtection>>,
    ) -> Self {
        let limit = options.max_stream_bytes;
        let mut events = sse_core::SseStream::with_decoder(sse_core::SseDecoder::with_limit(
            std::num::NonZeroUsize::new(limit).expect("validated stream limit"),
        ));
        events.attach(match &protection {
            Some(_) => scanned(bytes),
            None => bytes,
        });
        let reading = Reading {
            events,
            answer: AssistantAnswer::default(),
            metadata: metadata.clone(),
            max_text: options.max_text_bytes,
            finished: false,
            unchecked: Unchecked::armed(protection.as_ref()),
            protection,
        };
        let output = stream::unfold(reading, |mut reading| async move {
            if reading.finished {
                return None;
            }
            loop {
                let result = match reading.events.next().await {
                    Some(Ok(sse_core::SseEvent::Message(event))) => {
                        // With a store, no event reaches the caller before it is
                        // checked, and an event with empty data cannot be checked.
                        let observed = match &reading.protection {
                            Some(protection) => protection.observe_event(&event.data).await,
                            None => Ok(()),
                        };
                        match observed {
                            Ok(()) if event.data.is_empty() => continue,
                            Ok(()) => reading.fold(&event.data),
                            Err(error) => {
                                reading.unchecked.disarm();
                                Err(error)
                            }
                        }
                    }
                    Some(Ok(_)) => continue,
                    // The body failed while it was read.
                    Some(Err(failed)) => {
                        let error = match failed {
                            sse_core::SseStreamError::Inner(error) => error,
                            _ => Error::Stream(AssistantStreamError::Protocol),
                        };
                        Err(reading.withheld(error).await)
                    }
                    None => Err(Error::Stream(AssistantStreamError::Incomplete)),
                };
                match result {
                    Ok(None) => continue,
                    Ok(Some(event)) => {
                        reading.finished = matches!(event, AssistantEvent::Answer(_));
                        if reading.finished {
                            reading.unchecked.disarm();
                        }
                        return Some((Ok(event), reading));
                    }
                    Err(error) => {
                        reading.finished = true;
                        // The server's stream ended here, or this event's mark is
                        // stored. Any other failure leaves bytes of the answer
                        // unread, and dropping the reader marks the store for them.
                        if matches!(
                            error,
                            Error::Api(_)
                                | Error::Stream(
                                    AssistantStreamError::Incomplete
                                        | AssistantStreamError::LateMirrored
                                )
                        ) {
                            reading.unchecked.disarm();
                        }
                        let error = failure(error, &reading.metadata);
                        return Some((Err(error), reading));
                    }
                }
            }
        });
        Self {
            run_permit: None,
            inner: Some(Box::pin(output)),
            metadata,
            deadline,
            deadline_sleep: deadline.map(|deadline| Box::pin(tokio::time::sleep_until(deadline))),
        }
    }

    pub fn metadata(&self) -> &CallMetadata {
        &self.metadata
    }

    pub async fn next(&mut self) -> Option<Result<AssistantEvent, CallFailure>> {
        StreamExt::next(self).await
    }

    #[cfg(all(test, feature = "blocking"))]
    pub(crate) fn observe_pending(&mut self, observer: std::sync::mpsc::Sender<()>) {
        let mut inner = self.inner.take().expect("opened stream");
        let mut observer = Some(observer);
        self.inner = Some(Box::pin(stream::poll_fn(move |cx| {
            let result = inner.as_mut().poll_next(cx);
            if result.is_pending() {
                if let Some(observer) = observer.take() {
                    observer.send(()).unwrap();
                }
            }
            result
        })));
    }
}

impl Stream for AssistantStream {
    type Item = Result<AssistantEvent, CallFailure>;

    fn poll_next(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Option<Self::Item>> {
        if self.inner.is_none() {
            return Poll::Ready(None);
        }
        if self
            .deadline
            .is_some_and(|deadline| Instant::now() >= deadline)
            || self
                .deadline_sleep
                .as_mut()
                .is_some_and(|sleep| sleep.as_mut().poll(cx).is_ready())
        {
            self.inner.take();
            self.run_permit.take();
            return Poll::Ready(Some(Err(failure(Error::Timeout, &self.metadata))));
        }
        // The deadline must wake an actively pending poll as well as a later poll.
        let result = self
            .inner
            .as_mut()
            .expect("checked stream")
            .as_mut()
            .poll_next(cx);
        if matches!(
            result,
            Poll::Ready(None)
                | Poll::Ready(Some(Err(_)))
                | Poll::Ready(Some(Ok(AssistantEvent::Answer(_))))
        ) {
            self.inner.take();
            self.run_permit.take();
        }
        result
    }
}

impl Reading {
    /// The error for a body that failed while it was read. With a store the answer
    /// is refused and the store marked before the error is returned, as for a body
    /// that fails after its head on every other path.
    async fn withheld(&mut self, error: Error) -> Error {
        match &self.protection {
            Some(protection) => {
                self.unchecked.disarm();
                protection.refuse().await
            }
            None => error,
        }
    }

    fn fold(&mut self, data: &str) -> Result<Option<AssistantEvent>, Error> {
        let protocol = || Error::Stream(AssistantStreamError::Protocol);
        if data == "[DONE]" {
            if self.answer.run_id.is_empty() {
                return Err(Error::Stream(AssistantStreamError::Incomplete));
            }
            return Ok(Some(AssistantEvent::Answer(std::mem::take(
                &mut self.answer,
            ))));
        }
        let value: Value = decode_answer(data.as_bytes()).map_err(|_| protocol())?;
        if !value.is_object() {
            return Err(protocol());
        }
        if let Some(error) = value.get("error") {
            if !error.is_object() {
                return Err(protocol());
            }
            let status = match error.get("status") {
                None => 503,
                Some(status) => status
                    .as_u64()
                    .and_then(|n| u16::try_from(n).ok())
                    .filter(|n| (400..=599).contains(n))
                    .ok_or_else(protocol)?,
            };
            let body = serde_json::to_vec(&serde_json::json!({"detail": error}))
                .map_err(|_| protocol())?;
            let mut error = crate::ApiError::from_response(status, &HeaderMap::new(), &body);
            error
                .request_id
                .get_or_insert_with(|| self.metadata.request_id.clone());
            return Err(Error::Api(Box::new(error)));
        }
        let object = value.get("object").and_then(Value::as_str);
        if object.is_none() && value.get("mirrored") == Some(&Value::Bool(true)) {
            if self.answer.mirrored {
                return Ok(None);
            }
            if !self.answer.text.is_empty() {
                return Err(Error::Stream(AssistantStreamError::LateMirrored));
            }
            self.answer.mirrored = true;
            return Ok(Some(AssistantEvent::Mirrored));
        }
        match object {
            Some("loom.citations") => {
                self.citations(value)?;
                Ok(None)
            }
            Some("chat.completion.chunk") => self.delta(value),
            _ => Ok(None),
        }
    }

    fn citations(&mut self, value: Value) -> Result<(), Error> {
        #[derive(Deserialize, Default)]
        #[serde(default)]
        struct Citations {
            citations: Vec<AssistantCitation>,
            support: Option<String>,
            unknown_names: Vec<String>,
            steps: Vec<AssistantStep>,
            steps_cut: bool,
        }
        let data: Citations = serde_json::from_value(value)
            .map_err(|_| Error::Stream(AssistantStreamError::Protocol))?;
        self.answer.citations = data.citations;
        self.answer.support = match data.support.as_deref() {
            Some("supported") => AssistantSupport::Supported,
            Some("unsupported") => AssistantSupport::Unsupported,
            Some("none") => AssistantSupport::None,
            _ => AssistantSupport::Unchecked,
        };
        self.answer.unknown_names = data.unknown_names;
        self.answer.steps = data.steps;
        self.answer.steps_cut = data.steps_cut;
        Ok(())
    }

    fn delta(&mut self, value: Value) -> Result<Option<AssistantEvent>, Error> {
        #[derive(Deserialize, Default)]
        #[serde(default)]
        struct Chunk {
            id: Option<String>,
            model: Option<String>,
            choices: Vec<Choice>,
            usage: Option<Usage>,
        }
        #[derive(Deserialize)]
        struct Choice {
            delta: Delta,
        }
        #[derive(Deserialize, Default)]
        #[serde(default)]
        struct Delta {
            content: Option<String>,
        }
        #[derive(Deserialize, Default)]
        #[serde(default)]
        struct Usage {
            prompt_tokens: u64,
            completion_tokens: u64,
        }
        let chunk: Chunk = serde_json::from_value(value)
            .map_err(|_| Error::Stream(AssistantStreamError::Protocol))?;
        if self.answer.run_id.is_empty() {
            self.answer.run_id = chunk.id.unwrap_or_default();
        }
        if self.answer.model.is_empty() {
            self.answer.model = chunk.model.unwrap_or_default();
        }
        if let Some(usage) = chunk.usage {
            self.answer.prompt_tokens = usage.prompt_tokens;
            self.answer.completion_tokens = usage.completion_tokens;
        }
        let text: String = chunk
            .choices
            .into_iter()
            .filter_map(|choice| choice.delta.content)
            .collect();
        if text.len() > self.max_text.saturating_sub(self.answer.text.len()) {
            return Err(Error::Stream(AssistantStreamError::TextLimit));
        }
        if text.is_empty() {
            return Ok(None);
        }
        self.answer.text.push_str(&text);
        Ok(Some(AssistantEvent::Text(text)))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_body_ends_between_events_after_a_blank_line_of_any_line_end() {
        for (body, between) in [
            (&b""[..], true),
            (b"\n", true),
            (b"\r", true),
            (b"\r\n", true),
            (b"data: x\n\n", true),
            (b"data: x\r\n\r\n", true),
            (b"data: x\r\r", true),
            (b"data: x\n\r", true),
            (b"data: x\r\n\n", true),
            (b"data: x\n\r\n", true),
            (b": comment\n\n", true),
            (b"data: x", false),
            (b"data: x\n", false),
            (b"data: x\r", false),
            (b"data: x\r\n", false),
            (b"data: x\n\ndata: y", false),
            (b"data: x\n\nd", false),
            (b"\xef\xbb\xbf", false),
        ] {
            // One chunk, and one byte at a time: the answer is the body's, not the read's.
            for step in [body.len().max(1), 1] {
                let mut scan = Scan::default();
                for chunk in body.chunks(step) {
                    assert!(scan.read(chunk), "{body:?}");
                }
                assert_eq!(ends_between_events(&scan.tail), between, "{body:?}");
            }
        }
    }

    #[test]
    fn a_character_split_across_reads_is_utf8_and_a_stray_byte_is_not() {
        let text = "data: 世界\n\n".as_bytes();
        for split in 1..text.len() {
            let mut scan = Scan::default();
            assert!(scan.read(&text[..split]), "{split}");
            assert!(scan.read(&text[split..]), "{split}");
            assert!(scan.partial.is_empty(), "{split}");
        }
        for stray in [&b"data: \xff\n\n"[..], b"data: \xe4\xb8\n\n", b"\x80"] {
            let mut scan = Scan::default();
            assert!(!stray.chunks(1).all(|chunk| scan.read(chunk)), "{stray:?}");
            assert!(!Scan::default().read(stray), "{stray:?}");
        }
    }

    #[tokio::test]
    async fn cancelling_after_decoder_consumes_partial_json_or_utf8_preserves_bytes() {
        let data = "data: {\"object\":\"chat.completion.chunk\",\"id\":\"run\",\"choices\":[{\"delta\":{\"content\":\"世界\"}}]}\n\n";
        for split in [15, data.find('世').unwrap() + 1] {
            let (sender, mut receiver) = tokio::sync::mpsc::channel(1);
            let bytes: ByteStream = Box::pin(stream::poll_fn(move |cx| receiver.poll_recv(cx)));
            let mut stream = AssistantStream::from_bytes(
                bytes,
                CallMetadata::new("request-1", 1),
                AssistantOptions::default(),
                None,
                None,
            );
            sender
                .send(Ok(Bytes::copy_from_slice(&data.as_bytes()[..split])))
                .await
                .unwrap();
            {
                let mut next = std::pin::pin!(stream.next());
                let result = std::future::poll_fn(|cx| Poll::Ready(next.as_mut().poll(cx))).await;
                assert!(result.is_pending());
                // This source yields the exact partial frame in one poll.
                // Freed capacity proves it reached the decoder before cancellation.
                assert_eq!(sender.capacity(), 1);
            }
            sender
                .send(Ok(Bytes::copy_from_slice(&data.as_bytes()[split..])))
                .await
                .unwrap();
            assert_eq!(
                stream.next().await.unwrap().unwrap(),
                AssistantEvent::Text("世界".into())
            );
            sender
                .send(Ok(Bytes::from_static(b"data: [DONE]\n\n")))
                .await
                .unwrap();
            let AssistantEvent::Answer(answer) = stream.next().await.unwrap().unwrap() else {
                panic!("expected completed answer")
            };
            assert_eq!(answer.text, "世界");
            assert!(stream.next().await.is_none());
        }
    }
}
