use bytes::Bytes;
use futures_util::{stream, StreamExt};

#[tokio::test]
async fn framing_survives_every_byte_boundary() {
    for newline in ["\n", "\r\n", "\r"] {
        let wire = format!(
            "\u{feff}: heartbeat{newline}{newline}data: héllo{newline}data: 世界{newline}{newline}data:{newline}{newline}\u{feff}data: ignored{newline}{newline}data: done{newline}{newline}"
        );
        for split in 1..=wire.len() {
            let chunks = wire
                .as_bytes()
                .chunks(split)
                .map(|chunk| Ok::<_, std::io::Error>(Bytes::copy_from_slice(chunk)));
            let mut events = sse_core::SseStream::new(stream::iter(chunks));
            let mut messages = Vec::new();
            while let Some(event) = events.next().await {
                if let sse_core::SseEvent::Message(event) = event.unwrap() {
                    messages.push(event.data);
                }
            }
            assert_eq!(messages, ["héllo\n世界", "", "done"]);
            assert!(events.next().await.is_none());
        }
    }
}
