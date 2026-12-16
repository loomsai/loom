use std::sync::Arc;

use tokio::sync::{mpsc, oneshot};
use tokio::task::AbortHandle;

use super::{outside_runtime, worker_error, Client, Worker};
use crate::{
    AssistantAnswer, AssistantEvent, AssistantOptions, CallFailure, CallMetadata, CallResult,
};

/// Synchronous Assistant methods on the client's shared runtime.
pub struct Assistant<'a> {
    client: &'a Client,
}

impl Client {
    pub fn assistant(&self) -> Assistant<'_> {
        Assistant { client: self }
    }
}

type Item = Option<Result<AssistantEvent, CallFailure>>;
type Demand = oneshot::Sender<Item>;

impl Assistant<'_> {
    pub fn stream(&self, question: &str) -> Result<AssistantStream, CallFailure> {
        self.stream_with_options(question, AssistantOptions::default())
    }

    pub fn stream_with_options(
        &self,
        question: &str,
        options: AssistantOptions,
    ) -> Result<AssistantStream, CallFailure> {
        let question = question.to_owned();
        let (demand, abort, metadata) = self.client.submit(move |client| async move {
            let stream = client
                .assistant()
                .stream_with_options(&question, options)
                .await?;
            Ok(spawn_stream(stream))
        })?;
        Ok(AssistantStream {
            _worker: Arc::clone(&self.client.worker),
            demand: Some(demand),
            abort,
            metadata,
        })
    }

    pub fn ask(&self, question: &str) -> Result<AssistantAnswer, CallFailure> {
        Ok(self
            .ask_with_options(question, AssistantOptions::default())?
            .data)
    }

    pub fn ask_with_options(
        &self,
        question: &str,
        options: AssistantOptions,
    ) -> Result<CallResult<AssistantAnswer>, CallFailure> {
        let mut stream = self.stream_with_options(question, options)?;
        while let Some(event) = stream.next() {
            if let AssistantEvent::Answer(data) = event? {
                return Ok(CallResult {
                    data,
                    metadata: stream.metadata.clone(),
                });
            }
        }
        Err(worker_error())
    }
}

fn spawn_stream(
    mut stream: crate::AssistantStream,
) -> (mpsc::Sender<Demand>, AbortHandle, CallMetadata) {
    let metadata = stream.metadata().clone();
    let (demand, mut requests) = mpsc::channel::<Demand>(1);
    let task = tokio::spawn(async move {
        while let Some(reply) = requests.recv().await {
            let event = stream.next().await;
            let finished = matches!(
                event,
                None | Some(Err(_)) | Some(Ok(AssistantEvent::Answer(_)))
            );
            if finished {
                // Destroy the async owner before publishing terminal delivery.
                drop(stream);
                let _ = reply.send(event);
                break;
            }
            if reply.send(event).is_err() {
                break;
            }
        }
    });
    (demand, task.abort_handle(), metadata)
}

/// An owned iterator. Dropping it aborts its task and releases the connection.
///
/// Each next requests one event through a bounded channel on the client's shared
/// runtime. The stream does not create an OS thread.
pub struct AssistantStream {
    // The task must not own a Worker: its last owner closes and joins the runtime.
    _worker: Arc<Worker>,
    demand: Option<mpsc::Sender<Demand>>,
    abort: AbortHandle,
    metadata: CallMetadata,
}

impl AssistantStream {
    pub fn metadata(&self) -> &CallMetadata {
        &self.metadata
    }

    fn stop(&mut self) {
        self.demand.take();
        self.abort.abort();
    }
}

impl Iterator for AssistantStream {
    type Item = Result<AssistantEvent, CallFailure>;

    fn next(&mut self) -> Item {
        let demand = self.demand.as_ref()?;
        if let Err(error) = outside_runtime() {
            self.stop();
            return Some(Err(CallFailure {
                error,
                metadata: Some(Box::new(self.metadata.clone())),
            }));
        }
        let (reply, receiver) = oneshot::channel();
        let result = if demand.blocking_send(reply).is_err() {
            Err(())
        } else {
            receiver.blocking_recv().map_err(|_| ())
        };
        let event = result.unwrap_or_else(|_| {
            let mut error = worker_error();
            error.metadata = Some(Box::new(self.metadata.clone()));
            Some(Err(error))
        });
        if matches!(
            event,
            None | Some(Err(_)) | Some(Ok(AssistantEvent::Answer(_)))
        ) {
            self.stop();
        }
        event
    }
}

impl Drop for AssistantStream {
    fn drop(&mut self) {
        self.stop();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ordinary_http_completes_after_stream_network_read_is_observed_pending() {
        use std::io::{Read, Write};
        use std::time::Duration;

        fn request(socket: &mut std::net::TcpStream) -> String {
            socket
                .set_read_timeout(Some(Duration::from_secs(2)))
                .unwrap();
            let mut bytes = Vec::new();
            let mut byte = [0];
            while !bytes.ends_with(b"\r\n\r\n") {
                socket.read_exact(&mut byte).unwrap();
                bytes.push(byte[0]);
            }
            let headers = String::from_utf8(bytes).unwrap();
            let length = headers
                .lines()
                .find_map(|line| {
                    let (name, value) = line.split_once(':')?;
                    name.eq_ignore_ascii_case("content-length")
                        .then(|| value.trim().parse::<usize>().unwrap())
                })
                .unwrap_or(0);
            socket.read_exact(&mut vec![0; length]).unwrap();
            headers
        }

        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let (release, released) = std::sync::mpsc::channel();
        let peer = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            assert!(request(&mut stream).starts_with("POST /v1/assistant/chat/completions "));
            stream.write_all(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n").unwrap();
            let (mut ordinary, _) = listener.accept().unwrap();
            assert!(request(&mut ordinary).starts_with("GET /v1/whoami "));
            ordinary
                .write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 11\r\n\r\n{\"ok\":true}")
                .unwrap();
            released.recv_timeout(Duration::from_secs(2)).unwrap();
            let body = b"data: {\"object\":\"chat.completion.chunk\",\"id\":\"run\",\"choices\":[{\"delta\":{\"content\":\"first\"}}]}\n\n";
            write!(stream, "{:x}\r\n", body.len()).unwrap();
            stream.write_all(body).unwrap();
            stream.write_all(b"\r\n").unwrap();
            let mut byte = [0];
            assert_eq!(stream.read(&mut byte).unwrap(), 0);
        });
        let client = Client::builder("org", "ns", "bot")
            .base_url(url)
            .api_key("token")
            .timeout(Duration::from_secs(1))
            .build()
            .unwrap();
        let (observed, pending) = std::sync::mpsc::channel();
        let (demand, abort, metadata) = client
            .submit(move |client| async move {
                let mut stream = client.assistant().stream("q").await?;
                stream.observe_pending(observed);
                Ok(spawn_stream(stream))
            })
            .unwrap();
        let mut stream = AssistantStream {
            _worker: Arc::clone(&client.worker),
            demand: Some(demand),
            abort,
            metadata,
        };
        let (done, completed) = std::sync::mpsc::channel();
        let reader = std::thread::spawn(move || {
            let event = stream.next().unwrap().unwrap();
            drop(stream);
            done.send(event).unwrap();
        });
        pending
            .recv_timeout(Duration::from_secs(2))
            .expect("stream must reach a pending body read before ordinary dispatch");
        let result: serde_json::Value = client
            .request_json(crate::RouteRequest::get("/v1/whoami"))
            .unwrap();
        assert_eq!(result, serde_json::json!({"ok": true}));
        assert!(matches!(
            completed.try_recv(),
            Err(std::sync::mpsc::TryRecvError::Empty)
        ));
        release.send(()).unwrap();
        assert_eq!(
            completed.recv_timeout(Duration::from_secs(2)).unwrap(),
            AssistantEvent::Text("first".into())
        );
        reader.join().unwrap();
        peer.join().unwrap();
    }

    #[test]
    fn aborted_task_wakes_pending_next_once_with_metadata_and_keeps_worker_alive() {
        let client = Client::builder("org", "ns", "bot")
            .base_url("http://127.0.0.1:1")
            .api_key("token")
            .build()
            .unwrap();
        let (demand, abort, waiting) = client
            .submit(|_| async {
                let (demand, mut requests) = mpsc::channel::<Demand>(1);
                let (waiting, received) = std::sync::mpsc::channel();
                let task = tokio::spawn(async move {
                    let _reply = requests.recv().await.unwrap();
                    waiting.send(()).unwrap();
                    std::future::pending::<()>().await;
                });
                Ok((demand, task.abort_handle(), received))
            })
            .unwrap();
        let mut metadata = CallMetadata::new("request-1", 1);
        metadata.record_response(200, &reqwest::header::HeaderMap::new());
        let mut stream = AssistantStream {
            _worker: Arc::clone(&client.worker),
            demand: Some(demand),
            abort: abort.clone(),
            metadata,
        };
        let pending = std::thread::spawn(move || {
            let failure = stream.next().unwrap().unwrap_err();
            assert_eq!(failure.metadata.as_ref().unwrap().status, Some(200));
            assert_eq!(failure.metadata.unwrap().request_id, "request-1");
            assert!(stream.next().is_none());
        });
        waiting
            .recv_timeout(std::time::Duration::from_secs(2))
            .unwrap();
        abort.abort();
        pending.join().unwrap();
        assert!(matches!(
            client.assistant().ask(" ").unwrap_err().error,
            crate::Error::Input(_)
        ));
    }
}
