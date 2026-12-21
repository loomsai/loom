use crate::{
    credentials_lock::{CredentialLock, WriteClaim},
    CredentialFuture, CredentialProvider, Error,
};
use reqwest::{blocking::Client, redirect::Policy, Url};
use serde_json::Value;
use std::{
    fs,
    io::Write,
    path::{Path, PathBuf},
    time::{Duration, Instant, SystemTime},
};

/// A login profile in the credentials file shared with the Python and TypeScript SDKs.
///
/// The server binding is checked before every use and again under the renewal lock.
/// Refreshing runs on a worker which finishes saving even if its caller is cancelled.
#[derive(Clone)]
pub struct StoredLogin {
    path: PathBuf,
    profile: String,
    server: String,
}
impl std::fmt::Debug for StoredLogin {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("StoredLogin").finish_non_exhaustive()
    }
}

impl StoredLogin {
    pub fn from_file(path: impl Into<PathBuf>, profile: impl Into<String>) -> Result<Self, Error> {
        Self::load(path.into(), profile.into(), None)
    }

    /// The login of `profile` in the file at `path`. No server is held until the entry
    /// is read, so an entry that cannot be read advises a sign-in at `server`, the
    /// address the caller was given, and names the profile alone without one.
    pub(crate) fn load(
        path: PathBuf,
        profile: String,
        server: Option<&str>,
    ) -> Result<Self, Error> {
        let sign_in = login_command(&profile, server);
        let data = read(&path, &sign_in)?;
        let entry = entry(&data, &profile, &sign_in)?;
        Self::from_snapshot(path, profile, entry, &sign_in)
    }

    pub fn profile(profile: impl Into<String>) -> Result<Self, Error> {
        Self::from_file(default_path()?, profile)
    }

    pub fn server(&self) -> &str {
        &self.server
    }

    pub(crate) fn discover(server: &str) -> Result<Option<Self>, Error> {
        let path = match default_path() {
            Ok(path) => path,
            Err(_) => return Ok(None),
        };
        if !path.exists() {
            return Ok(None);
        }
        let name = std::env::var("LOOM_PROFILE")
            .ok()
            .filter(|s| !s.trim().is_empty())
            .unwrap_or_else(|| "default".into());
        let sign_in = login_command(name.trim(), Some(server));
        let data = match read(&path, &sign_in) {
            Ok(data) => data,
            Err(_) => return Ok(None),
        };
        let Some(entry) = data["profiles"].get(name.trim()) else {
            return Ok(None);
        };
        if !entry["server"]
            .as_str()
            .is_some_and(|stored| same_server(stored, server))
        {
            return Ok(None);
        }
        Self::from_snapshot(path, name.trim().to_owned(), entry, &sign_in).map(Some)
    }

    fn from_snapshot(
        path: PathBuf,
        profile: String,
        stored: &Value,
        sign_in: &str,
    ) -> Result<Self, Error> {
        let server = stored["server"]
            .as_str()
            .ok_or_else(|| login_required(sign_in))?;
        let server = validate_server(server)?;
        Ok(Self {
            path,
            profile,
            server: server.as_str().trim_end_matches('/').to_owned(),
        })
    }

    /// The `loom login` that signs this profile in again at its server.
    fn sign_in(&self) -> String {
        login_command(&self.profile, Some(&self.server))
    }

    fn read_bound(&self, sign_in: &str) -> Result<Value, Error> {
        let data = read(&self.path, sign_in)?;
        let stored = entry(&data, &self.profile, sign_in)?;
        if !stored["server"]
            .as_str()
            .is_some_and(|stored| same_server(stored, &self.server))
        {
            return Err(Error::Configuration(
                "login profile belongs to another server".into(),
            ));
        }
        Ok(data)
    }

    fn obtain(&self, rejected: Option<&str>) -> Result<String, Error> {
        self.obtain_until(rejected, Instant::now() + Duration::from_secs(90))
    }

    fn obtain_until(&self, rejected: Option<&str>, deadline: Instant) -> Result<String, Error> {
        let sign_in = self.sign_in();
        let data = self.read_bound(&sign_in)?;
        if let Some(access) = usable_access(entry(&data, &self.profile, &sign_in)?, rejected, 60.0)
        {
            return Ok(access.to_owned());
        }
        let parent = self
            .path
            .parent()
            .filter(|p| !p.as_os_str().is_empty())
            .unwrap_or(Path::new("."));
        let lock = match CredentialLock::acquire(parent, deadline) {
            Ok(lock) => lock,
            Err(Error::Credentials {
                retryable: true, ..
            }) => {
                let data = self.read_bound(&sign_in)?;
                return unavailable(entry(&data, &self.profile, &sign_in)?, rejected);
            }
            Err(error) => return Err(error),
        };
        let mut data = self.read_bound(&sign_in)?;
        let mut stored = entry(&data, &self.profile, &sign_in)?.clone();
        if let Some(access) = usable_access(&stored, rejected, 60.0) {
            return Ok(access.to_owned());
        }
        let refresh = stored["refresh_token"]
            .as_str()
            .filter(|s| !s.is_empty())
            .ok_or_else(|| login_required(&sign_in))?
            .to_owned();
        // A rotating refresh token must not be spent without a publication reservation.
        let claim = lock.claim_write(&sign_in)?;
        let http = Client::builder()
            .redirect(Policy::none())
            .retry(reqwest::retry::never())
            .build()
            .map_err(|_| refresh_failed())?;
        let timeout = match left(deadline, 30) {
            Ok(timeout) => timeout,
            Err(_) => return unavailable(&stored, rejected),
        };
        let meta = match http
            .get(format!(
                "{}/.well-known/oauth-authorization-server",
                self.server
            ))
            .timeout(timeout)
            .send()
        {
            Ok(meta) => meta,
            Err(_) => return unavailable(&stored, rejected),
        };
        let status = meta.status();
        if status.as_u16() == 429 || status.is_server_error() {
            return unavailable(&stored, rejected);
        }
        if !status.is_success() && status.as_u16() != 404 {
            return Err(login_required(&sign_in));
        }
        let meta: Value = match meta.json() {
            Ok(meta) => meta,
            Err(_) => return unavailable(&stored, rejected),
        };
        let endpoint = if status.as_u16() == 404 {
            // An org host that hands sign-in to its deployment's own host names that host
            // in a 404 and still serves its token endpoint, so a session signed in here
            // keeps refreshing here. Any other 404 is a build without sign-in: retry later.
            if !meta["authorization_server"].is_string() {
                return unavailable(&stored, rejected);
            }
            format!("{}/oauth/token", self.server)
        } else {
            let base = validate_server(&self.server)?;
            for key in ["device_authorization_endpoint", "token_endpoint"] {
                let Some(endpoint) = meta[key].as_str() else {
                    return unavailable(&stored, rejected);
                };
                let endpoint = validate_server(endpoint)?;
                if endpoint.origin() != base.origin() {
                    return Err(Error::Configuration(
                        "OAuth endpoint belongs to another server".into(),
                    ));
                }
            }
            meta["token_endpoint"]
                .as_str()
                .ok_or_else(refresh_failed)?
                .to_owned()
        };
        let timeout = match left(deadline, 60) {
            Ok(timeout) => timeout,
            Err(_) => return unavailable(&stored, rejected),
        };
        let response = http
            .post(&endpoint)
            .timeout(timeout)
            .form(&[
                ("grant_type", "refresh_token"),
                ("refresh_token", &refresh),
                ("client_id", "loom-cli"),
            ])
            .send();
        let response = match response {
            Ok(response) => response,
            Err(_) => return unavailable(&stored, rejected),
        };
        let status = response.status();
        let marked = response.headers().contains_key("loom-sessions");
        // Old builds cannot know a session minted by a newer build.
        if stored["marked"].as_bool() == Some(true) && status.is_client_error() && !marked {
            return unavailable(&stored, rejected);
        }
        if status.as_u16() == 429 || status.is_server_error() {
            return unavailable(&stored, rejected);
        }
        let answer: Value = match response.json() {
            Ok(answer) => answer,
            Err(_) if status.as_u16() == 200 => return unavailable(&stored, rejected),
            Err(_) => Value::Null,
        };
        if status.as_u16() == 400 && answer["error"] == "invalid_grant" {
            if let Some(profiles) = data["profiles"].as_object_mut() {
                profiles.remove(&self.profile);
            }
            write(&self.path, &data, &lock, &claim, &sign_in)?;
            return Err(login_required(&sign_in));
        }
        if status.as_u16() == 403 && answer["error"] == "access_denied" {
            // Refused while it lasts, such as a suspended org: signing in again is refused too.
            let why = answer["error_description"]
                .as_str()
                .unwrap_or("access_denied");
            return Err(Error::Credentials {
                message: format!("refreshing the login session was refused: {why}"),
                retryable: false,
            });
        }
        if status.as_u16() != 200 {
            return Err(login_required(&sign_in));
        }
        if !answer.is_object() {
            return unavailable(&stored, rejected);
        }
        let access = answer["access_token"]
            .as_str()
            .filter(|s| !s.trim().is_empty())
            .ok_or_else(|| login_required(&sign_in))?;
        let refresh = answer["refresh_token"]
            .as_str()
            .filter(|s| !s.trim().is_empty())
            .ok_or_else(|| login_required(&sign_in))?;
        crate::auth::Auth::header(access)?;
        let expires = answer
            .get("expires_in")
            .map_or(Some(3600), Value::as_u64)
            .filter(|seconds| *seconds > 0 && *seconds <= i64::MAX as u64)
            .ok_or_else(|| login_required(&sign_in))?;
        stored["access_token"] = access.into();
        stored["refresh_token"] = refresh.into();
        stored["expires_at"] = serde_json::json!(now() + expires as f64);
        stored["marked"] = serde_json::json!(marked || stored["marked"].as_bool() == Some(true));
        data["profiles"][&self.profile] = stored;
        write(&self.path, &data, &lock, &claim, &sign_in)?;
        Ok(access.to_owned())
    }

    fn run(&self, rejected: Option<String>) -> CredentialFuture<'_> {
        let login = self.clone();
        Box::pin(async move {
            tokio::task::spawn_blocking(move || login.obtain(rejected.as_deref()))
                .await
                .map_err(|_| login_required(&self.sign_in()))?
        })
    }
}
impl CredentialProvider for StoredLogin {
    fn server(&self) -> Option<&str> {
        Some(&self.server)
    }
    fn token(&self) -> CredentialFuture<'_> {
        self.run(None)
    }
    fn refresh<'a>(&'a self, rejected: &'a str) -> CredentialFuture<'a> {
        self.run(Some(rejected.to_owned()))
    }
}

pub(crate) fn default_path() -> Result<PathBuf, Error> {
    std::env::var_os("HOME")
        .or_else(|| std::env::var_os("USERPROFILE"))
        .map(|home| PathBuf::from(home).join(".loom/credentials"))
        .ok_or_else(|| Error::Configuration("cannot locate login credentials directory".into()))
}
fn validate_server(server: &str) -> Result<Url, Error> {
    let url =
        Url::parse(server).map_err(|_| Error::Configuration("invalid login server URL".into()))?;
    if !matches!(url.scheme(), "http" | "https")
        || url.host_str().is_none()
        || !url.username().is_empty()
        || url.password().is_some()
        || url.query().is_some()
        || url.fragment().is_some()
    {
        return Err(Error::Configuration("invalid login server URL".into()));
    }
    Ok(url)
}

pub(crate) fn same_server(a: &str, b: &str) -> bool {
    let (Ok(a), Ok(b)) = (validate_server(a), validate_server(b)) else {
        return false;
    };
    a.origin() == b.origin() && a.path().trim_end_matches('/') == b.path().trim_end_matches('/')
}
// `sign_in` is the `loom login` an error of `read`, `entry` or `write` advises.
fn read(path: &Path, sign_in: &str) -> Result<Value, Error> {
    let data: Value = serde_json::from_slice(&fs::read(path).map_err(|_| login_required(sign_in))?)
        .map_err(|_| login_required(sign_in))?;
    if !data["profiles"].is_object() {
        return Err(login_required(sign_in));
    }
    Ok(data)
}
fn entry<'a>(data: &'a Value, profile: &str, sign_in: &str) -> Result<&'a Value, Error> {
    data["profiles"]
        .get(profile)
        .filter(|e| e.is_object())
        .ok_or_else(|| login_required(sign_in))
}
fn write(
    path: &Path,
    data: &Value,
    lock: &CredentialLock,
    claim: &WriteClaim,
    sign_in: &str,
) -> Result<(), Error> {
    let parent = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    let mut tmp = tempfile::NamedTempFile::new_in(parent).map_err(|_| save_failed(sign_in))?;
    serde_json::to_writer(&mut tmp, data).map_err(|_| save_failed(sign_in))?;
    tmp.flush().map_err(|_| save_failed(sign_in))?;
    tmp.as_file().sync_all().map_err(|_| save_failed(sign_in))?;
    lock.validate_write(claim, sign_in)?;
    tmp.persist(path).map_err(|_| save_failed(sign_in))?;
    Ok(())
}
fn now() -> f64 {
    SystemTime::now()
        .duration_since(SystemTime::UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs_f64()
}
fn left(deadline: Instant, seconds: u64) -> Result<Duration, Error> {
    let remaining = deadline.saturating_duration_since(Instant::now());
    if remaining.is_zero() {
        Err(refresh_failed())
    } else {
        Ok(remaining.min(Duration::from_secs(seconds)))
    }
}
fn login_required(sign_in: &str) -> Error {
    Error::Credentials {
        message: format!("login session is unavailable; run `{sign_in}` again"),
        retryable: false,
    }
}

/// What a sign-in line shows for a server address it does not repeat.
const SERVER_PLACEHOLDER: &str = "<server-url>";

/// The `loom login` that signs `profile` in at `server`, as an error names it:
/// `loom login --server <address> --profile <profile>`, one line a POSIX shell splits
/// back into those words. The profile is always named: the shell that runs the line
/// need not hold this process's `LOOM_PROFILE`. Without a server, where the client
/// holds none, the line names the profile alone. The address is repeated as given
/// when `validate_server` accepts it and it holds no `@`; no part of any other
/// address is in the line.
pub(crate) fn login_command(profile: &str, server: Option<&str>) -> String {
    let mut words = vec!["loom".to_owned(), "login".to_owned()];
    // One word when the value begins with `-`, which as a word of its own a parser
    // reads as an option.
    let mut option = |flag: &str, value: &str| {
        if value.starts_with('-') {
            words.push(format!("{flag}={value}"));
        } else {
            words.extend([flag.to_owned(), value.to_owned()]);
        }
    };
    if let Some(server) = server.filter(|server| !server.is_empty()) {
        let accepted = validate_server(server).is_ok() && !server.contains('@');
        let shown = if accepted { server } else { SERVER_PLACEHOLDER };
        option("--server", shown);
    }
    option("--profile", profile);
    let line = words
        .iter()
        .map(|word| shell_word(word))
        .collect::<Vec<_>>()
        .join(" ");
    let mut shown = String::with_capacity(line.len());
    for c in line.chars() {
        match c {
            c if crate::client::printable(c) => shown.push(c),
            '\n' => shown.push_str("\\n"),
            '\r' => shown.push_str("\\r"),
            '\t' => shown.push_str("\\t"),
            c if (c as u32) < 0x100 => shown.push_str(&format!("\\x{:02x}", c as u32)),
            c if (c as u32) < 0x1_0000 => shown.push_str(&format!("\\u{:04x}", c as u32)),
            c => shown.push_str(&format!("\\U{:08x}", c as u32)),
        }
    }
    shown
}

/// `word` as a POSIX shell reads it back: bare when it holds only characters a shell
/// reads as themselves, else between single quotes.
fn shell_word(word: &str) -> String {
    let bare = |c: char| c.is_ascii_alphanumeric() || "_@%+=:,./-".contains(c);
    if !word.is_empty() && word.chars().all(bare) {
        word.to_owned()
    } else {
        format!("'{}'", word.replace('\'', r#"'"'"'"#))
    }
}
fn refresh_failed() -> Error {
    Error::Credentials {
        message: "login refresh is unavailable; retry later".into(),
        retryable: true,
    }
}
fn unavailable(stored: &Value, rejected: Option<&str>) -> Result<String, Error> {
    // Check after the failure: a token live before the refresh may have expired.
    usable_access(stored, rejected, 0.0)
        .map(str::to_owned)
        .ok_or_else(refresh_failed)
}
fn usable_access<'a>(stored: &'a Value, rejected: Option<&str>, margin: f64) -> Option<&'a str> {
    let access = stored["access_token"].as_str().unwrap_or_default();
    let expires = stored["expires_at"].as_f64().unwrap_or_default();
    if !access.is_empty()
        && expires.is_finite()
        && expires > now() + margin
        && rejected != Some(access)
    {
        Some(access)
    } else {
        None
    }
}
fn save_failed(sign_in: &str) -> Error {
    Error::Configuration(format!(
        "cannot save login credentials; run `{sign_in}` again"
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fixture(expires_in: f64) -> (tempfile::TempDir, StoredLogin) {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("credentials");
        let data = serde_json::json!({"profiles": {"test": {
            "server": "https://example.test",
            "access_token": "live-access",
            "refresh_token": "refresh",
            "expires_at": now() + expires_in
        }}});
        fs::write(&path, serde_json::to_vec(&data).unwrap()).unwrap();
        let login = StoredLogin::from_file(path, "test").unwrap();
        (dir, login)
    }

    /// Every row of the table the Loom clients share answers its `login_rust` where the
    /// row holds one, else its `login`. The file is read at run time from the
    /// repository, and a missing or short file fails.
    #[test]
    fn the_sign_in_line_is_the_shared_tables_row() {
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../testdata/sign_in_commands.json"
        );
        let raw = fs::read(path).unwrap_or_else(|error| panic!("{path}: {error}"));
        let table: Value = serde_json::from_slice(&raw).expect("the sign-in table");
        let rows = table["rows"].as_array().expect("the table's rows");
        assert!(rows.len() >= 16, "the table holds {} rows", rows.len());
        for row in rows {
            let name = row["name"].as_str().expect("a row's name");
            let profile = row["profile"].as_str().expect("a row's profile");
            let expected = row
                .get("login_rust")
                .unwrap_or(&row["login"])
                .as_str()
                .expect("a row's line");
            assert_eq!(
                login_command(profile, row["server"].as_str()),
                expected,
                "{name}"
            );
        }
        let placeholder = "loom login --server '<server-url>' --profile default";
        for (profile, server, line) in [
            // Repeated as given, not in the URL parser's form.
            (
                "work",
                "https://EXAMPLE.org:443/base/",
                "loom login --server https://EXAMPLE.org:443/base/ --profile work",
            ),
            ("default", "ftp://loom.example/base", placeholder),
            ("default", "https://loom.example?", placeholder),
        ] {
            assert_eq!(login_command(profile, Some(server)), line, "{server}");
        }
    }

    #[test]
    fn a_login_built_for_a_refused_address_names_no_part_of_it() {
        let (_dir, login) = fixture(3600.0);
        let server = "https://ci:made-up@loom.example/base?key=word";
        let error = StoredLogin::load(login.path.clone(), "absent".into(), Some(server))
            .unwrap_err()
            .to_string();
        assert_eq!(
            error,
            "credential error: login session is unavailable; \
             run `loom login --server '<server-url>' --profile absent` again"
        );
        for part in ["ci:made-up", "loom.example", "key=word"] {
            assert!(!error.contains(part), "{part}");
        }
    }

    #[test]
    fn discovery_binds_checked_snapshot_not_replaced_file() {
        let (_dir, login) = fixture(3600.0);
        let checked = read(&login.path, "").unwrap();
        assert!(same_server(
            checked["profiles"]["test"]["server"].as_str().unwrap(),
            login.server()
        ));
        let mut replacement = checked.clone();
        replacement["profiles"]["test"]["server"] = "https://other.test".into();
        replacement["profiles"]["test"]["access_token"] = "other-server-secret".into();
        fs::write(&login.path, serde_json::to_vec(&replacement).unwrap()).unwrap();

        let discovered = StoredLogin::from_snapshot(
            login.path.clone(),
            "test".into(),
            &checked["profiles"]["test"],
            "",
        )
        .unwrap();
        assert_eq!(discovered.server(), "https://example.test");
        assert!(matches!(
            discovered.obtain_until(None, Instant::now() + Duration::from_millis(100)),
            Err(Error::Configuration(_))
        ));
    }

    #[test]
    fn live_access_does_not_wait_for_unrelated_refresh_lock() {
        let (dir, login) = fixture(3600.0);
        let _holder =
            CredentialLock::acquire(dir.path(), Instant::now() + Duration::from_secs(1)).unwrap();
        assert_eq!(
            login
                .obtain_until(None, Instant::now() + Duration::from_millis(100))
                .unwrap(),
            "live-access"
        );
    }

    #[test]
    fn renewal_lock_timeout_falls_back_to_live_access() {
        let (dir, login) = fixture(30.0);
        let _holder =
            CredentialLock::acquire(dir.path(), Instant::now() + Duration::from_secs(1)).unwrap();
        assert_eq!(
            login
                .obtain_until(None, Instant::now() + Duration::from_millis(100))
                .unwrap(),
            "live-access"
        );
    }

    #[test]
    fn renewal_lock_timeout_refuses_expired_or_rejected_access() {
        for (expires_in, rejected) in [(-1.0, None), (30.0, Some("live-access"))] {
            let (dir, login) = fixture(expires_in);
            let _holder =
                CredentialLock::acquire(dir.path(), Instant::now() + Duration::from_secs(1))
                    .unwrap();
            let error = login
                .obtain_until(rejected, Instant::now() + Duration::from_millis(100))
                .unwrap_err();
            assert!(matches!(
                error,
                Error::Credentials {
                    retryable: true,
                    ..
                }
            ));
        }
    }

    #[test]
    fn binding_error_precedes_refresh_lock_contention() {
        let (dir, login) = fixture(30.0);
        let mut data = read(&login.path, "").unwrap();
        data["profiles"]["test"]["server"] = "https://other.test".into();
        fs::write(&login.path, serde_json::to_vec(&data).unwrap()).unwrap();
        let _holder =
            CredentialLock::acquire(dir.path(), Instant::now() + Duration::from_secs(1)).unwrap();
        let error = login
            .obtain_until(None, Instant::now() + Duration::from_millis(100))
            .unwrap_err();
        assert!(matches!(
            error,
            Error::Configuration(message) if message == "login profile belongs to another server"
        ));
    }

    #[test]
    fn removed_profile_precedes_refresh_lock_contention() {
        let (dir, login) = fixture(30.0);
        fs::write(&login.path, br#"{"profiles":{}}"#).unwrap();
        let _holder =
            CredentialLock::acquire(dir.path(), Instant::now() + Duration::from_secs(1)).unwrap();
        let error = login
            .obtain_until(None, Instant::now() + Duration::from_millis(100))
            .unwrap_err();
        assert!(matches!(
            error,
            Error::Credentials {
                retryable: false,
                ..
            }
        ));
    }

    #[test]
    fn server_identity_normalizes_origin_and_preserves_base_path() {
        for (a, b) in [
            ("https://example.test", "HTTPS://EXAMPLE.TEST:443/"),
            ("http://example.test:80/base/", "http://example.test/base"),
            ("https://éxample.test", "https://xn--xample-9ua.test"),
        ] {
            assert!(same_server(a, b), "{a}, {b}");
        }
        for other in [
            "http://example.test",
            "https://other.test",
            "https://example.test:8443",
            "https://example.test/base",
            "https://user@example.test",
            "https://example.test?secret=1",
        ] {
            assert!(!same_server("https://example.test", other), "{other}");
        }
    }
}
