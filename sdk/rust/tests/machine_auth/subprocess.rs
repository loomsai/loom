use super::*;

const CHILD: &str = "machine_auth::subprocess::environment_child";

#[tokio::test]
async fn environment_precedence_and_machine_failures_are_isolated() {
    for case in [
        "machine",
        "blank-key",
        "blank-env-key",
        "blank-proof",
        "human",
        "blank-id",
        "static",
        "env-key",
        "provider",
        "profile",
        "missing",
        "pem",
        "key-file",
        "secret",
        "file",
        "github",
        "rotate",
    ] {
        let dir = tempfile::tempdir().unwrap();
        std::fs::create_dir(dir.path().join(".loom")).unwrap();
        let credentials = dir.path().join(".loom/credentials");
        let proof = dir.path().join("proof");
        std::fs::write(&proof, "file-proof").unwrap();
        let failure = matches!(case, "missing" | "pem" | "key-file" | "secret");
        let machine = matches!(
            case,
            "machine"
                | "blank-key"
                | "blank-env-key"
                | "blank-proof"
                | "file"
                | "github"
                | "rotate"
        );
        let responses = if failure {
            vec![]
        } else if case == "rotate" {
            vec![tokens("machine", 3600.0), tokens("rotated", 3600.0)]
        } else if machine {
            vec![tokens("machine", 3600.0), ok()]
        } else {
            vec![ok()]
        };
        let server = Server::new(responses);
        let issuer = Server::new(if case == "github" {
            vec![response(200, json!({"value":"github-proof"}), "")]
        } else {
            vec![]
        });
        let expires = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_secs()
            + 3600;
        std::fs::write(&credentials,json!({"profiles":{"default":{"server":server.url,"access_token":"human","expires_at":expires}}}).to_string()).unwrap();
        std::fs::write(dir.path().join(".loom/token"), "legacy").unwrap();
        let before = std::fs::read(&credentials).unwrap();
        let mut command = Command::new(std::env::current_exe().unwrap());
        command
            .args(["--exact", CHILD, "--nocapture", "--test-threads=1"])
            .env_clear()
            .env("HOME", dir.path())
            .env("LOOM_MACHINE_TEST_CASE", case)
            .env("LOOM_BASE_URL", &server.url)
            .env("LOOM_CLIENT_ID", "build-agent")
            .env("LOOM_WORKLOAD_TOKEN", "env-proof")
            .env("LOOM_WORKLOAD_TOKEN_FILE", &proof)
            .env("ACTIONS_ID_TOKEN_REQUEST_URL", &issuer.url)
            .env("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "runner-secret")
            .env("LOOM_WORKLOAD_AUDIENCE", "aud")
            .kill_on_drop(true);
        if let Some(profile) = std::env::var_os("LLVM_PROFILE_FILE") {
            command.env("LLVM_PROFILE_FILE", profile);
        }
        match case {
            "static" | "env-key" | "provider" | "profile" | "missing" => {
                command
                    .env_remove("LOOM_WORKLOAD_TOKEN")
                    .env_remove("LOOM_WORKLOAD_TOKEN_FILE")
                    .env_remove("LOOM_WORKLOAD_AUDIENCE");
            }
            "blank-env-key" => {
                command.env("LOOM_API_KEY", " \t ");
            }
            "blank-proof" => {
                command.env("LOOM_WORKLOAD_TOKEN", " \t ");
            }
            "human" => {
                command.env_remove("LOOM_CLIENT_ID");
            }
            "blank-id" => {
                command.env("LOOM_CLIENT_ID", " \t ");
            }
            "file" => {
                command.env_remove("LOOM_WORKLOAD_TOKEN");
            }
            "github" => {
                command
                    .env_remove("LOOM_WORKLOAD_TOKEN")
                    .env_remove("LOOM_WORKLOAD_TOKEN_FILE");
            }
            "pem" => {
                command.env("LOOM_CLIENT_KEY", "pem-secret");
            }
            "key-file" => {
                command.env("LOOM_CLIENT_KEY_FILE", "key-secret");
            }
            "secret" => {
                command.env("LOOM_CLIENT_KEY_SECRET", "aws-secret");
            }
            _ => {}
        }
        if case == "env-key" {
            command.env("LOOM_API_KEY", "env-static");
        }
        let output = tokio::time::timeout(Duration::from_secs(10), command.output())
            .await
            .unwrap()
            .unwrap();
        assert!(
            output.status.success(),
            "{case}: {}\n{}",
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        );
        assert_eq!(std::fs::read(&credentials).unwrap(), before);
        assert_eq!(
            std::fs::read_to_string(dir.path().join(".loom/token")).unwrap(),
            "legacy"
        );
        if failure {
            assert!(server.requests.lock().await.try_recv().is_err());
        } else if case == "rotate" {
            assert_exchange(&server.request().await, "env-proof");
            assert_exchange(&server.request().await, "rotated-proof");
        } else {
            let expected = if machine {
                let proof = match case {
                    "file" | "blank-proof" => "file-proof",
                    "github" => "github-proof",
                    _ => "env-proof",
                };
                assert_exchange(&server.request().await, proof);
                "machine"
            } else {
                match case {
                    "static" => "static",
                    "env-key" => "env-static",
                    "provider" => "provided",
                    _ => "human",
                }
            };
            assert_eq!(
                server.request().await.headers["authorization"],
                format!("Bearer {expected}")
            );
        }
        if case == "github" {
            assert_eq!(
                issuer.request().await.headers["authorization"],
                "Bearer runner-secret"
            );
        } else {
            assert!(issuer.requests.lock().await.try_recv().is_err());
        }
    }
}

#[tokio::test]
async fn environment_child() {
    let Ok(case) = std::env::var("LOOM_MACHINE_TEST_CASE") else {
        return;
    };
    if case == "rotate" {
        let login = MachineLogin::from_env(std::env::var("LOOM_BASE_URL").unwrap())
            .unwrap()
            .unwrap();
        assert_eq!(login.token().await.unwrap(), "machine");
        std::env::set_var("LOOM_WORKLOAD_TOKEN", "rotated-proof");
        assert_eq!(login.refresh("machine").await.unwrap(), "rotated");
        return;
    }
    let mut builder = Client::builder("org", "ns", "bot");
    match case.as_str() {
        "static" => builder = builder.api_key("static"),
        "blank-key" => builder = builder.api_key(" \t "),
        "provider" => {
            struct Provided;
            impl CredentialProvider for Provided {
                fn token(&self) -> clickhouse_loom::CredentialFuture<'_> {
                    Box::pin(async { Ok("provided".into()) })
                }
            }
            builder = builder.credential_provider(Provided);
        }
        "profile" => builder = builder.profile("default"),
        _ => {}
    }
    if matches!(case.as_str(), "missing" | "pem" | "key-file" | "secret") {
        let error = builder
            .build()
            .expect_err("machine configuration must fail");
        assert!(!error.retryable());
        assert!(!format!("{error:?} {error}").contains("secret"));
    } else {
        assert!(!builder.build().unwrap().get("key").await.unwrap().found);
    }
}
