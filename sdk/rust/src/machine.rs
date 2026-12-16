use crate::{CredentialFuture, CredentialProvider, Error};
use reqwest::{blocking::Client, header::HeaderValue, redirect::Policy, Url};
use serde_json::Value;
use std::{
    env, fs,
    io::Read,
    path::PathBuf,
    sync::{Arc, Condvar, Mutex},
    time::{Duration, Instant},
};

const MAX_RESPONSE: u64 = 64 * 1024;
const MAX_PROOF: u64 = 1024 * 1024;

/// Acquires and renews an in-memory Loom token using a workload's OIDC proof.
///
/// Environment discovery reads `LOOM_CLIENT_ID` and selects `LOOM_WORKLOAD_TOKEN`,
/// then `LOOM_WORKLOAD_TOKEN_FILE`, then GitHub Actions with
/// `LOOM_WORKLOAD_AUDIENCE`. Proofs are read again for every exchange. GitHub
/// workflows need `permissions: id-token: write`.
///
/// Clones share acquisition and the cached token. A failed proactive renewal
/// retains an unexpired token; an expired or HTTP-401-rejected token is not reused.
/// No credentials are persisted. PEM assertions and Secrets Manager are unsupported.
///
/// ```no_run
/// use clickhouse_loom::{Client, MachineLogin};
///
/// let login = MachineLogin::from_token_file(
///     "https://loom.example", "build-agent", "/var/run/oidc-token",
/// )?;
/// let client = Client::builder("org", "namespace", "build-agent")
///     .credential_provider(login)
///     .build()?;
/// # Ok::<(), clickhouse_loom::Error>(())
/// ```
#[derive(Clone)]
pub struct MachineLogin {
    server: String,
    client_id: String,
    proof: Proof,
    timeout: Duration,
    shared: Arc<(Mutex<State>, Condvar)>,
}

#[derive(Clone)]
enum Proof {
    Token(String),
    File(PathBuf),
    Github {
        url: Url,
        bearer: String,
        audience: String,
    },
    Environment,
}

#[derive(Default)]
struct State {
    token: Option<CachedToken>,
    acquiring: bool,
}

struct CachedToken {
    value: String,
    expires: Instant,
    renew: Instant,
    rejected: bool,
}

impl std::fmt::Debug for MachineLogin {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("MachineLogin").finish_non_exhaustive()
    }
}

impl MachineLogin {
    /// Use a supplied proof. For rotating proofs, use a file or environment discovery.
    pub fn from_token(
        server: impl AsRef<str>,
        client_id: impl Into<String>,
        token: impl Into<String>,
    ) -> Result<Self, Error> {
        Self::new(
            server.as_ref(),
            client_id.into(),
            Proof::Token(proof_text(token.into())?),
        )
    }

    /// Reread a rotating UTF-8 token file on every exchange.
    pub fn from_token_file(
        server: impl AsRef<str>,
        client_id: impl Into<String>,
        path: impl Into<PathBuf>,
    ) -> Result<Self, Error> {
        let path = path.into();
        if path.as_os_str().is_empty() {
            return Err(invalid("workload token file is empty"));
        }
        Self::new(server.as_ref(), client_id.into(), Proof::File(path))
    }

    /// Request a fresh proof from the runner's OIDC endpoint on every exchange.
    pub fn github_actions(
        server: impl AsRef<str>,
        client_id: impl Into<String>,
        request_url: impl AsRef<str>,
        request_token: impl Into<String>,
        audience: impl Into<String>,
    ) -> Result<Self, Error> {
        let proof = github_proof(request_url.as_ref(), request_token.into(), audience.into())?;
        Self::new(server.as_ref(), client_id.into(), proof)
    }

    /// Discover workload authentication, or return `None` when no client ID is set.
    ///
    /// An incomplete machine configuration fails instead of falling back to a
    /// person's stored login. Explicit providers do not read machine environment settings.
    pub fn from_env(server: impl AsRef<str>) -> Result<Option<Self>, Error> {
        let Some(client_id) = env_text("LOOM_CLIENT_ID") else {
            return Ok(None);
        };
        reject_keys()?;
        environment_proof()?;
        Self::new(server.as_ref(), client_id, Proof::Environment).map(Some)
    }

    /// Set the acquisition budget, including waiting for another caller and both
    /// GitHub and Loom requests. The default is 30 seconds.
    pub fn timeout(mut self, timeout: Duration) -> Result<Self, Error> {
        if timeout.is_zero() || Instant::now().checked_add(timeout).is_none() {
            return Err(invalid(
                "machine acquisition timeout must be positive and finite",
            ));
        }
        self.timeout = timeout;
        Ok(self)
    }

    fn new(server: &str, client_id: String, proof: Proof) -> Result<Self, Error> {
        let mut url = http_url(server)?;
        if url.query().is_some() {
            return Err(invalid("machine server URL cannot contain a query"));
        }
        url.set_path(&format!("{}/", url.path().trim_end_matches('/')));
        if client_id.trim().is_empty() {
            return Err(invalid("machine client ID is empty"));
        }
        Ok(Self {
            server: url.as_str().trim_end_matches('/').into(),
            client_id: client_id.trim().into(),
            proof,
            timeout: Duration::from_secs(30),
            shared: Arc::new((Mutex::new(State::default()), Condvar::new())),
        })
    }

    fn obtain(&self, rejected: Option<&str>, deadline: Instant) -> Result<String, Error> {
        let (mutex, ready) = &*self.shared;
        let mut state = mutex.lock().unwrap_or_else(|e| e.into_inner());
        loop {
            let now = Instant::now();
            if let Some(token) = &mut state.token {
                if rejected == Some(token.value.as_str()) {
                    // A rejected token stays unusable even if its replacement fails.
                    token.rejected = true;
                }
                if !token.rejected
                    && now < token.expires
                    && (now < token.renew || rejected.is_some())
                {
                    return Ok(token.value.clone());
                }
            }
            let remaining = match left(deadline) {
                Ok(remaining) => remaining,
                Err(error) => return fallback(&mut state, error),
            };
            if !state.acquiring {
                state.acquiring = true;
                break;
            }
            state = ready
                .wait_timeout(state, remaining)
                .unwrap_or_else(|e| e.into_inner())
                .0;
        }
        drop(state);
        let fetched = self.fetch(deadline);
        let mut state = mutex.lock().unwrap_or_else(|e| e.into_inner());
        state.acquiring = false;
        let answer = match fetched {
            Ok(token)
                if state
                    .token
                    .as_ref()
                    .is_some_and(|cached| cached.rejected && cached.value == token.value) =>
            {
                Err(invalid("machine exchange returned a rejected token"))
            }
            Ok(token) => {
                let value = token.value.clone();
                state.token = Some(token);
                Ok(value)
            }
            Err(error) => fallback(&mut state, error),
        };
        ready.notify_all();
        answer
    }

    fn fetch(&self, deadline: Instant) -> Result<CachedToken, Error> {
        let http = Client::builder()
            .redirect(Policy::none())
            .retry(reqwest::retry::never())
            .timeout(left(deadline)?)
            .build()
            .map_err(|_| unavailable("cannot create machine HTTP client"))?;
        let source = match &self.proof {
            Proof::Environment => {
                reject_keys()?;
                environment_proof()?
            }
            proof => proof.clone(),
        };
        let proof = match source {
            Proof::Token(token) => token,
            Proof::File(path) => {
                if !fs::metadata(&path)
                    .map_err(|_| unavailable("cannot inspect workload token file"))?
                    .is_file()
                {
                    return Err(invalid("workload token file must be a regular file"));
                }
                let mut options = fs::OpenOptions::new();
                options.read(true);
                // A rotation must not turn open into an indefinite FIFO wait.
                #[cfg(unix)]
                {
                    use std::os::unix::fs::OpenOptionsExt;
                    options.custom_flags(libc::O_NONBLOCK);
                }
                let mut file = options
                    .open(path)
                    .map_err(|_| unavailable("cannot read workload token file"))?;
                if !file
                    .metadata()
                    .map_err(|_| unavailable("cannot inspect workload token file"))?
                    .is_file()
                {
                    return Err(invalid("workload token file must be a regular file"));
                }
                file_proof(&mut file)?
            }
            Proof::Github {
                mut url,
                bearer,
                audience,
            } => {
                let query: Vec<_> = url
                    .query_pairs()
                    .filter(|(key, _)| key != "audience")
                    .map(|(key, value)| (key.into_owned(), value.into_owned()))
                    .collect();
                url.query_pairs_mut()
                    .clear()
                    .extend_pairs(query)
                    .append_pair("audience", &audience);
                let mut header = HeaderValue::from_str(&format!("Bearer {bearer}"))
                    .map_err(|_| invalid("invalid GitHub runner bearer"))?;
                header.set_sensitive(true);
                let response = http
                    .get(url)
                    .header(reqwest::header::AUTHORIZATION, header)
                    .timeout(left(deadline)?)
                    .send()
                    .map_err(|_| unavailable("GitHub OIDC request failed"))?;
                let body = answer(response)?;
                proof_text(
                    body["value"]
                        .as_str()
                        .ok_or_else(|| invalid("GitHub OIDC response has no value"))?
                        .into(),
                )?
            }
            Proof::Environment => unreachable!("environment proof is resolved before acquisition"),
        };
        // The issuer's lifetime must include time spent receiving the response.
        let exchange_started = Instant::now();
        let response = http
            .post(format!("{}/oauth/token", self.server))
            .timeout(left(deadline)?)
            .form(&[
                (
                    "grant_type",
                    "urn:ietf:params:oauth:grant-type:token-exchange",
                ),
                ("client_id", self.client_id.as_str()),
                ("subject_token", proof.as_str()),
                ("subject_token_type", "urn:ietf:params:oauth:token-type:jwt"),
            ])
            .send()
            .map_err(|_| unavailable("machine token exchange failed"))?;
        let body = answer(response)?;
        let value = body["access_token"]
            .as_str()
            .ok_or_else(|| invalid("machine response has no access_token"))?
            .trim()
            .to_owned();
        if value.is_empty() || crate::auth::Auth::header(&value).is_err() {
            return Err(invalid("machine response has an invalid access_token"));
        }
        let seconds = match body.get("expires_in") {
            None => 3600.0,
            Some(value) => value
                .as_f64()
                .filter(|seconds| seconds.is_finite() && *seconds > 0.0)
                .ok_or_else(|| invalid("machine expires_in must be a positive finite number"))?,
        };
        let life = Duration::try_from_secs_f64(seconds)
            .map_err(|_| invalid("machine expires_in is out of range"))?;
        if life.is_zero() {
            return Err(invalid("machine expires_in is too short"));
        }
        let expires = exchange_started
            .checked_add(life)
            .ok_or_else(|| invalid("machine expires_in is out of range"))?;
        left(deadline)?;
        let remaining = expires
            .checked_duration_since(Instant::now())
            .filter(|remaining| !remaining.is_zero())
            .ok_or_else(|| unavailable("machine token expired during exchange"))?;
        Ok(CachedToken {
            value,
            expires,
            renew: expires - Duration::from_secs(300).min(remaining / 2),
            rejected: false,
        })
    }

    fn acquire(&self, rejected: Option<String>) -> CredentialFuture<'_> {
        let login = self.clone();
        let deadline = Instant::now() + self.timeout;
        Box::pin(async move {
            if let Some(token) = &rejected {
                login.invalidate(token);
            }
            let shared = login.shared.clone();
            let worker =
                tokio::task::spawn_blocking(move || login.obtain(rejected.as_deref(), deadline));
            match tokio::time::timeout_at(tokio::time::Instant::from_std(deadline), worker).await {
                Ok(result) => {
                    result.map_err(|_| unavailable("machine credential worker stopped"))?
                }
                Err(_) => fallback(
                    &mut shared.0.lock().unwrap_or_else(|e| e.into_inner()),
                    unavailable("machine credential acquisition timed out"),
                ),
            }
        })
    }
}

impl CredentialProvider for MachineLogin {
    fn server(&self) -> Option<&str> {
        Some(&self.server)
    }

    fn token(&self) -> CredentialFuture<'_> {
        self.acquire(None)
    }

    fn invalidate(&self, rejected: &str) {
        let mut state = self.shared.0.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(token) = &mut state.token {
            if token.value == rejected {
                token.rejected = true;
            }
        }
    }

    fn refresh<'a>(&'a self, rejected: &'a str) -> CredentialFuture<'a> {
        self.acquire(Some(rejected.into()))
    }
}

fn fallback(state: &mut State, error: Error) -> Result<String, Error> {
    let now = Instant::now();
    if let Some(token) = &mut state.token {
        if !token.rejected && now < token.expires {
            token.renew = token.expires.min(now + Duration::from_secs(30));
            return Ok(token.value.clone());
        }
    }
    Err(error)
}

fn http_url(text: &str) -> Result<Url, Error> {
    let url = Url::parse(text).map_err(|_| invalid("invalid machine HTTP URL"))?;
    if !matches!(url.scheme(), "http" | "https")
        || url.host_str().is_none()
        || !url.username().is_empty()
        || url.password().is_some()
        || url.fragment().is_some()
    {
        return Err(invalid(
            "machine HTTP URL must have no credentials or fragment",
        ));
    }
    Ok(url)
}

fn github_proof(url: &str, bearer: String, audience: String) -> Result<Proof, Error> {
    let bearer = proof_text(bearer)?;
    if audience.trim().is_empty() {
        return Err(invalid("GitHub OIDC audience is empty"));
    }
    HeaderValue::from_str(&format!("Bearer {bearer}"))
        .map_err(|_| invalid("invalid GitHub runner bearer"))?;
    Ok(Proof::Github {
        url: http_url(url)?,
        bearer,
        audience,
    })
}

fn reject_keys() -> Result<(), Error> {
    if [
        "LOOM_CLIENT_KEY_FILE",
        "LOOM_CLIENT_KEY",
        "LOOM_CLIENT_KEY_SECRET",
    ]
    .iter()
    .any(|name| env_text(name).is_some())
    {
        return Err(invalid(
            "PEM and Secrets Manager machine credentials are not supported",
        ));
    }
    Ok(())
}

fn environment_proof() -> Result<Proof, Error> {
    if let Some(token) = env_text("LOOM_WORKLOAD_TOKEN") {
        return Ok(Proof::Token(proof_text(token)?));
    }
    if let Some(path) = env_text("LOOM_WORKLOAD_TOKEN_FILE") {
        return Ok(Proof::File(path.into()));
    }
    github_proof(
        &env_text("ACTIONS_ID_TOKEN_REQUEST_URL").unwrap_or_default(),
        env_text("ACTIONS_ID_TOKEN_REQUEST_TOKEN").unwrap_or_default(),
        env_text("LOOM_WORKLOAD_AUDIENCE").unwrap_or_default(),
    )
    .map_err(|_| {
        invalid(
            "LOOM_CLIENT_ID requires a workload token, token file, or GitHub OIDC configuration",
        )
    })
}

fn env_text(name: &str) -> Option<String> {
    env::var(name)
        .ok()
        .map(|text| text.trim().to_owned())
        .filter(|text| !text.is_empty())
}

fn proof_text(text: String) -> Result<String, Error> {
    let text = text.trim();
    if text.is_empty() || text.len() as u64 > MAX_PROOF {
        return Err(invalid("workload proof is empty or too large"));
    }
    Ok(text.into())
}

fn file_proof(reader: impl Read) -> Result<String, Error> {
    let mut bytes = Vec::new();
    reader
        .take(MAX_PROOF + 1)
        .read_to_end(&mut bytes)
        .map_err(|_| unavailable("cannot read workload token file"))?;
    if bytes.len() as u64 > MAX_PROOF {
        return Err(invalid("workload proof is too large"));
    }
    let text = String::from_utf8(bytes)
        .map_err(|_| invalid("workload token file must contain UTF-8 text"))?;
    proof_text(text)
}

fn answer(mut response: reqwest::blocking::Response) -> Result<Value, Error> {
    let status = response.status();
    if status.as_u16() == 429 || status.is_server_error() {
        return Err(unavailable(
            "credential endpoint is temporarily unavailable",
        ));
    }
    if status.as_u16() != 200 {
        return Err(invalid("credential endpoint refused the request"));
    }
    let mut bytes = Vec::new();
    response
        .by_ref()
        .take(MAX_RESPONSE + 1)
        .read_to_end(&mut bytes)
        .map_err(|_| unavailable("cannot read credential response"))?;
    if bytes.len() as u64 > MAX_RESPONSE {
        return Err(invalid("credential response is too large"));
    }
    let value: Value =
        serde_json::from_slice(&bytes).map_err(|_| invalid("credential response is not JSON"))?;
    if !value.is_object() {
        return Err(invalid("credential response must be an object"));
    }
    Ok(value)
}

fn left(deadline: Instant) -> Result<Duration, Error> {
    deadline
        .checked_duration_since(Instant::now())
        .filter(|left| !left.is_zero())
        .ok_or_else(|| unavailable("machine credential acquisition timed out"))
}

fn invalid(message: &str) -> Error {
    Error::Credentials {
        message: message.into(),
        retryable: false,
    }
}

fn unavailable(message: &str) -> Error {
    Error::Credentials {
        message: message.into(),
        retryable: true,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    struct ReadFailure;

    impl Read for ReadFailure {
        fn read(&mut self, _bytes: &mut [u8]) -> std::io::Result<usize> {
            Err(std::io::Error::other("private filesystem detail"))
        }
    }

    #[test]
    fn file_read_failures_are_retryable_before_or_after_partial_data() {
        for prefix in ["", "private-proof"] {
            let reader = std::io::Cursor::new(prefix.as_bytes()).chain(ReadFailure);
            let error = file_proof(reader).unwrap_err();
            assert!(error.retryable(), "{error}");
            assert!(!error.to_string().contains("private"));
        }
        assert_eq!(
            file_proof("rotated-proof\n".as_bytes()).unwrap(),
            "rotated-proof"
        );
    }

    #[test]
    fn file_proof_checks_raw_size_and_utf8_before_trimming() {
        let mut proof = b"proof".to_vec();
        proof.resize(MAX_PROOF as usize, b' ');
        assert_eq!(file_proof(proof.as_slice()).unwrap(), "proof");
        proof.push(b' ');
        let error = file_proof(proof.as_slice()).unwrap_err();
        assert!(!error.retryable());
        assert!(error.to_string().contains("too large"));
        for data in [vec![], vec![b' '], vec![0xff]] {
            assert!(!file_proof(data.as_slice()).unwrap_err().retryable());
        }
    }

    fn cached(login: &MachineLogin, expires: Instant, renew: Instant) {
        login.shared.0.lock().unwrap().token = Some(CachedToken {
            value: "old".into(),
            expires,
            renew,
            rejected: false,
        });
    }

    #[test]
    fn overdue_renewal_with_exhausted_budget_retains_only_live_tokens() {
        let now = Instant::now();
        for (expired, rejected) in [(false, None), (true, None), (false, Some("old"))] {
            let login = MachineLogin::from_token("http://localhost:1", "bot", "proof").unwrap();
            cached(
                &login,
                if expired {
                    now
                } else {
                    now + Duration::from_secs(60)
                },
                now,
            );
            let result = login.obtain(rejected, now);
            if expired || rejected.is_some() {
                assert!(result.unwrap_err().retryable());
            } else {
                assert_eq!(result.unwrap(), "old");
                let renew = login.shared.0.lock().unwrap().token.as_ref().unwrap().renew;
                assert!(renew >= now + Duration::from_secs(30));
                assert!(renew < now + Duration::from_secs(31));
            }
        }
    }

    #[test]
    fn stale_rejection_reuses_a_live_replacement_even_when_renewal_is_due() {
        let now = Instant::now();
        let login = MachineLogin::from_token("http://localhost:1", "bot", "proof").unwrap();
        cached(&login, now + Duration::from_secs(60), now);
        assert_eq!(login.obtain(Some("older"), now).unwrap(), "old");
        assert!(
            !login
                .shared
                .0
                .lock()
                .unwrap()
                .token
                .as_ref()
                .unwrap()
                .rejected
        );
    }

    #[test]
    fn rejection_during_an_acquisition_prevents_its_failure_fallback() {
        let now = Instant::now();
        let login = MachineLogin::from_token("http://localhost:1", "bot", "proof").unwrap();
        cached(&login, now + Duration::from_secs(60), now);
        login.shared.0.lock().unwrap().acquiring = true;
        assert!(login.obtain(Some("old"), now).is_err());
        let mut state = login.shared.0.lock().unwrap();
        assert!(fallback(&mut state, unavailable("exchange failed")).is_err());
    }
}
