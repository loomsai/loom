use super::*;
use clickhouse_loom::{ClientBuilder, CredentialFuture, CredentialProvider, StoredLogin};
use std::panic::{catch_unwind, RefUnwindSafe, UnwindSafe};

struct Provider;

impl CredentialProvider for Provider {
    fn token(&self) -> CredentialFuture<'_> {
        Box::pin(async { Ok("provided-token".into()) })
    }
}

fn assert_unwind_traits<T: UnwindSafe + RefUnwindSafe>() {}

fn assert_catchable(builder: ClientBuilder) -> ClientBuilder {
    // Both borrowed inspection and moving the builder into a panic boundary are public uses.
    assert!(catch_unwind(|| format!("{builder:?}")).is_ok());
    catch_unwind(move || builder.consumer("panic-boundary")).unwrap()
}

fn login(server: &Server) -> (tempfile::TempDir, StoredLogin) {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("credentials");
    let expires = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs()
        + 3600;
    std::fs::write(
        &path,
        json!({"profiles": {"test": {
            "server": server.url,
            "access_token": "stored-token",
            "expires_at": expires
        }}})
        .to_string(),
    )
    .unwrap();
    (dir, StoredLogin::from_file(path, "test").unwrap())
}

#[test]
fn builders_keep_their_unwind_traits() {
    assert_unwind_traits::<ClientBuilder>();
    assert_unwind_traits::<StoredLogin>();
    assert_unwind_traits::<Provider>();
    #[cfg(feature = "blocking")]
    assert_unwind_traits::<clickhouse_loom::blocking::ClientBuilder>();
}

#[tokio::test]
async fn static_token_builder_crosses_panic_boundaries() {
    let server = Server::new(vec![response(
        200,
        json!({"found": false, "version": VERSION}),
        "",
    )]);
    let builder = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("static-token");
    let client = assert_catchable(builder).build().unwrap();
    client.get("key").await.unwrap();
    assert_eq!(
        server.request().await.headers["authorization"],
        "Bearer static-token"
    );
}

#[tokio::test]
async fn external_provider_builder_crosses_panic_boundaries() {
    let server = Server::new(vec![response(
        200,
        json!({"found": false, "version": VERSION}),
        "",
    )]);
    let builder = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .credential_provider(Arc::new(Provider));
    let client = assert_catchable(builder).build().unwrap();
    client.get("key").await.unwrap();
    assert_eq!(
        server.request().await.headers["authorization"],
        "Bearer provided-token"
    );
}

#[tokio::test]
async fn stored_login_builder_crosses_panic_boundaries() {
    let server = Server::new(vec![response(
        200,
        json!({"found": false, "version": VERSION}),
        "",
    )]);
    let (_dir, login) = login(&server);
    let builder = Client::builder("org", "ns", "bot").credential_provider(login);
    let client = assert_catchable(builder).build().unwrap();
    client.get("key").await.unwrap();
    assert_eq!(
        server.request().await.headers["authorization"],
        "Bearer stored-token"
    );
}

#[cfg(feature = "blocking")]
#[test]
fn blocking_builders_cross_panic_boundaries() {
    let server = Server::new(vec![]);
    let (_dir, login) = login(&server);
    let builders = [
        clickhouse_loom::blocking::Client::builder("org", "ns", "bot")
            .base_url(&server.url)
            .api_key("static-token"),
        clickhouse_loom::blocking::Client::builder("org", "ns", "bot")
            .base_url(&server.url)
            .credential_provider(Arc::new(Provider)),
        clickhouse_loom::blocking::Client::builder("org", "ns", "bot").credential_provider(login),
    ];
    for builder in builders {
        assert!(catch_unwind(|| format!("{builder:?}")).is_ok());
        let builder = catch_unwind(move || builder.consumer("panic-boundary")).unwrap();
        builder.build().unwrap();
    }
}
