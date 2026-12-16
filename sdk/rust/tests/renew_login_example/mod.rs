use super::*;
use std::{
    io::{BufRead, BufReader, Read, Write},
    net::TcpListener,
    thread,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

#[tokio::test]
async fn stored_login_read_sends_the_selected_namespace() {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let server = format!("http://{}", listener.local_addr().unwrap());
    listener.set_nonblocking(true).unwrap();
    let worker = thread::spawn(move || {
        let deadline = Instant::now() + Duration::from_secs(5);
        let mut stream = loop {
            assert!(Instant::now() < deadline, "example did not send a request");
            match listener.accept() {
                Ok((stream, _)) => break stream,
                Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                    thread::park_timeout(Duration::from_millis(5));
                }
                Err(error) => panic!("accept: {error}"),
            }
        };
        stream.set_nonblocking(false).unwrap();
        stream
            .set_read_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        stream
            .set_write_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        let mut reader = BufReader::new(&mut stream);
        let mut line = String::new();
        reader.read_line(&mut line).unwrap();
        assert!(line.starts_with("POST /v1/memory.get "));
        let mut length = 0;
        let mut authorized = false;
        loop {
            line.clear();
            assert!(reader.read_line(&mut line).unwrap() > 0);
            if line == "\r\n" {
                break;
            }
            let (name, value) = line.split_once(':').unwrap();
            if name.eq_ignore_ascii_case("content-length") {
                length = value.trim().parse().unwrap();
            }
            if name.eq_ignore_ascii_case("authorization") {
                authorized = value.trim() == "Bearer stored-token";
            }
        }
        let mut bytes = vec![0; length];
        reader.read_exact(&mut bytes).unwrap();
        let body: serde_json::Value = serde_json::from_slice(&bytes).unwrap();
        let (status, response) = if body.get("namespace").is_some() {
            ("200 OK", r#"{"found":false}"#)
        } else {
            (
                "422 Unprocessable Entity",
                r#"{"detail":"namespace is required"}"#,
            )
        };
        write!(
            stream,
            "HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{response}",
            response.len()
        )
        .unwrap();
        (authorized, body)
    });
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("credentials");
    let expires = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_secs()
        + 3600;
    std::fs::write(
        &path,
        serde_json::json!({
            "profiles": {
                "team": {
                    "server": server,
                    "access_token": "stored-token",
                    "refresh_token": "refresh-token",
                    "expires_at": expires,
                    "session": "example-test",
                    "marked": true
                }
            }
        })
        .to_string(),
    )
    .unwrap();
    let login = StoredLogin::from_file(path, "team").unwrap();
    let result = read_preference(login, "team-memory".into()).await;
    let (authorized, body) = worker.join().unwrap();
    assert!(!result.unwrap());
    assert!(authorized);
    assert_eq!(body["namespace"], "team-memory");
    assert_eq!(body["memory_key"], "preference");
    assert_eq!(body["org"], "");
}

#[test]
fn missing_or_blank_namespace_is_rejected() {
    for namespace in [None, Some(String::new()), Some(" \t ".into())] {
        let error = required_namespace(namespace).unwrap_err();
        assert_eq!(
            error,
            "set LOOM_NAMESPACE to a namespace your login can access"
        );
    }
    assert_eq!(
        required_namespace(Some("team-memory".into())).unwrap(),
        "team-memory"
    );
}
