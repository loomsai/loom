use crate::Error;
use serde_json::json;
use std::{
    fs, io,
    path::{Path, PathBuf},
    sync::mpsc,
    thread,
    time::{Duration, Instant, SystemTime},
};

const STALE: Duration = Duration::from_secs(60);

fn owner(path: &Path) -> String {
    fs::read_to_string(path.join("owner")).unwrap_or_default()
}
fn age(path: &Path) -> Duration {
    fs::metadata(path)
        .and_then(|m| m.modified())
        .ok()
        .and_then(|t| SystemTime::now().duration_since(t).ok())
        .unwrap_or_default()
}
fn touch(path: &Path) -> io::Result<()> {
    // Path-based directory timestamps must work on Windows and the minimum Rust version.
    #[allow(deprecated)]
    filetime::set_file_mtime(
        path,
        filetime::FileTime::from_system_time(SystemTime::now()),
    )
}
fn private_dir(path: &Path) -> io::Result<()> {
    let mut builder = fs::DirBuilder::new();
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        builder.mode(0o700);
    }
    builder.create(path)?;
    if let Err(error) = touch(path) {
        let _ = fs::remove_dir(path);
        return Err(error);
    }
    Ok(())
}
fn publish(tmp: &Path, path: &Path) -> io::Result<()> {
    // Writing the owner restores the file server's mtime; publish our clock instead.
    touch(tmp)?;
    fs::rename(tmp, path)
}
fn stale(path: &Path, held: &str, host: &str) -> bool {
    let age = age(path);
    if age > STALE {
        return true;
    }
    if age <= Duration::from_secs(20) {
        return false;
    }
    #[cfg(unix)]
    if let Ok(value) = serde_json::from_str::<serde_json::Value>(held) {
        if value["host"].as_str() == Some(host) {
            if let Some(pid) = value["pid"]
                .as_u64()
                .filter(|p| *p > 0 && *p <= i32::MAX as u64)
            {
                // Signal zero checks existence without signalling the process.
                return unsafe { libc::kill(pid as i32, 0) } == -1
                    && io::Error::last_os_error().raw_os_error() == Some(libc::ESRCH);
            }
        }
    }
    let _ = (held, host);
    false
}
fn remove(path: &Path) -> io::Result<()> {
    let tomb = path.with_file_name(format!(
        ".credentials.lock.d.{}.stale",
        uuid::Uuid::new_v4()
    ));
    match fs::rename(path, &tomb) {
        Ok(()) => fs::remove_dir_all(tomb),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(()),
        Err(e) => Err(e),
    }
}

/// Directory protocol shared with the Python and TypeScript SDKs.
pub(crate) struct CredentialLock {
    path: PathBuf,
    owner: String,
    stop: Option<mpsc::Sender<()>>,
    beat: Option<thread::JoinHandle<()>>,
}

pub(crate) struct WriteClaim {
    path: PathBuf,
    owner: String,
}
impl WriteClaim {
    fn acquire(path: PathBuf, kind: &str, deadline: Instant) -> Result<Self, Error> {
        Self::acquire_with_writer(path, kind, deadline, |path, held| fs::write(path, held))
    }

    fn acquire_with_writer(
        path: PathBuf,
        kind: &str,
        deadline: Instant,
        write_owner: impl FnOnce(&Path, &str) -> io::Result<()>,
    ) -> Result<Self, Error> {
        let held = json!({
            "pid": std::process::id(),
            "host": hostname::get().map_err(|_| failure())?.to_string_lossy(),
            "nonce": uuid::Uuid::new_v4().to_string(),
            "kind": kind,
        })
        .to_string();
        loop {
            match private_dir(&path) {
                Ok(()) => break,
                Err(e) if e.kind() == io::ErrorKind::AlreadyExists && Instant::now() < deadline => {
                    thread::sleep(Duration::from_millis(20));
                }
                Err(_) => return Err(failure()),
            }
        }
        // Existing claims may belong to paused writers and cannot be reclaimed.
        if write_owner(&path.join("owner"), &held).is_err() {
            let _ = fs::remove_dir_all(&path);
            return Err(failure());
        }
        Ok(Self { path, owner: held })
    }
}
impl Drop for WriteClaim {
    fn drop(&mut self) {
        if owner(&self.path) == self.owner {
            let _ = remove(&self.path);
        }
    }
}

impl CredentialLock {
    /// Fence writes against a stale-lock takeover, using the same claim as breakers.
    /// `sign_in` is the command a lost lock advises.
    pub(crate) fn claim_write(&self, sign_in: &str) -> Result<WriteClaim, Error> {
        let claim = self.path.with_file_name(".credentials.lock.d.breaking");
        let deadline = Instant::now() + Duration::from_secs(2);
        let claim = WriteClaim::acquire(claim, "write", deadline)?;
        self.validate_write(&claim, sign_in)?;
        Ok(claim)
    }
    pub(crate) fn validate_write(&self, claim: &WriteClaim, sign_in: &str) -> Result<(), Error> {
        if owner(&self.path) != self.owner || owner(&claim.path) != claim.owner {
            return Err(Error::Configuration(format!(
                "credentials lock ownership was lost; run `{sign_in}` again"
            )));
        }
        touch(&self.path).map_err(|_| failure())?;
        Ok(())
    }
    pub(crate) fn acquire(parent: &Path, deadline: Instant) -> Result<Self, Error> {
        let mut directories = fs::DirBuilder::new();
        directories.recursive(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            directories.mode(0o700);
        }
        directories.create(parent).map_err(|_| failure())?;
        let path = parent.join(".credentials.lock.d");
        let host = hostname::get()
            .map_err(|_| failure())?
            .to_string_lossy()
            .into_owned();
        let held = json!({"pid": std::process::id(), "host": host,
            "time": SystemTime::now().duration_since(SystemTime::UNIX_EPOCH).unwrap_or_default().as_secs_f64(),
            "nonce": uuid::Uuid::new_v4().to_string()}).to_string();
        let mut busy_tries = 0;
        loop {
            if Instant::now() >= deadline {
                return Err(Error::Credentials {
                    message: "credentials lock timed out".into(),
                    retryable: true,
                });
            }
            let tmp = parent.join(format!(".credentials.lock.d.{}.tmp", uuid::Uuid::new_v4()));
            private_dir(&tmp).map_err(|_| failure())?;
            if fs::write(tmp.join("owner"), &held).is_err() {
                let _ = fs::remove_dir_all(&tmp);
                return Err(failure());
            }
            let result = publish(&tmp, &path);
            let _ = fs::remove_dir_all(&tmp);
            if result.is_ok() {
                break;
            }
            if !path.exists() {
                // A holder can release after rename refused its nonempty directory.
                let kind = result.as_ref().unwrap_err().kind();
                if matches!(
                    kind,
                    io::ErrorKind::AlreadyExists | io::ErrorKind::DirectoryNotEmpty
                ) {
                    continue;
                }
                // Windows scanners and a just-released directory can refuse rename.
                if matches!(
                    kind,
                    io::ErrorKind::PermissionDenied | io::ErrorKind::ResourceBusy
                ) {
                    busy_tries += 1;
                    if busy_tries < 5 {
                        thread::sleep(Duration::from_millis(20));
                        continue;
                    }
                }
                return Err(failure());
            }
            busy_tries = 0;
            let previous = owner(&path);
            if stale(&path, &previous, &host) {
                let claim = parent.join(".credentials.lock.d.breaking");
                if let Ok(_claim) = WriteClaim::acquire(claim, "breaker", Instant::now()) {
                    if owner(&path) == previous && stale(&path, &previous, &host) {
                        remove(&path).map_err(|_| failure())?;
                    }
                }
            }
            thread::sleep(Duration::from_millis(20));
        }
        let (stop, stopped) = mpsc::channel();
        let beat_path = path.clone();
        let beat_owner = held.clone();
        let mut lock = Self {
            path,
            owner: held,
            stop: Some(stop),
            beat: None,
        };
        lock.beat = Some(
            thread::Builder::new()
                .name("loom-credential-heartbeat".into())
                .spawn(move || {
                    while stopped.recv_timeout(Duration::from_secs(10))
                        == Err(mpsc::RecvTimeoutError::Timeout)
                    {
                        if owner(&beat_path) == beat_owner {
                            let _ = touch(&beat_path);
                        }
                    }
                })
                .map_err(|_| failure())?,
        );
        Ok(lock)
    }
}
impl Drop for CredentialLock {
    fn drop(&mut self) {
        self.stop.take();
        if let Some(beat) = self.beat.take() {
            let _ = beat.join();
        }
        let claim = self.path.with_file_name(".credentials.lock.d.breaking");
        let deadline = Instant::now() + Duration::from_secs(2);
        let Ok(_claim) = WriteClaim::acquire(claim, "release", deadline) else {
            return;
        };
        if owner(&self.path) == self.owner {
            let _ = remove(&self.path);
        }
    }
}
fn failure() -> Error {
    Error::Configuration("cannot acquire or release credentials lock".into())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn publishing_uses_client_clock_instead_of_skewed_filesystem_clock() {
        let dir = tempfile::tempdir().unwrap();
        let tmp = dir.path().join("private");
        let path = dir.path().join(".credentials.lock.d");
        private_dir(&tmp).unwrap();
        let held = r#"{"pid":123,"host":"foreign","time":0}"#;
        fs::write(tmp.join("owner"), held).unwrap();
        #[allow(deprecated)]
        filetime::set_file_mtime(
            &tmp,
            filetime::FileTime::from_system_time(SystemTime::now() - Duration::from_secs(3600)),
        )
        .unwrap();
        publish(&tmp, &path).unwrap();
        assert!(!stale(&path, held, "foreign"));
        assert!(age(&path) < Duration::from_secs(5));
    }

    #[test]
    fn shared_directory_lock_serializes_contending_threads() {
        use std::sync::{
            atomic::{AtomicUsize, Ordering},
            Arc, Barrier,
        };
        let dir = tempfile::tempdir().unwrap();
        let path = Arc::new(dir.path().to_owned());
        let entrants = Arc::new(AtomicUsize::new(0));
        let barrier = Arc::new(Barrier::new(8));
        let workers: Vec<_> = (0..8)
            .map(|_| {
                let (path, entrants, barrier) = (path.clone(), entrants.clone(), barrier.clone());
                thread::spawn(move || {
                    barrier.wait();
                    for _ in 0..25 {
                        let _lock =
                            CredentialLock::acquire(&path, Instant::now() + Duration::from_secs(5))
                                .unwrap();
                        assert_eq!(entrants.fetch_add(1, Ordering::SeqCst), 0);
                        thread::yield_now();
                        assert_eq!(entrants.fetch_sub(1, Ordering::SeqCst), 1);
                    }
                })
            })
            .collect();
        for worker in workers {
            worker.join().unwrap();
        }
        assert_eq!(entrants.load(Ordering::SeqCst), 0);
        assert!(!dir.path().join(".credentials.lock.d").exists());
    }

    #[test]
    fn lock_wait_has_a_deadline_and_does_not_remove_live_owner() {
        let dir = tempfile::tempdir().unwrap();
        let lock =
            CredentialLock::acquire(dir.path(), Instant::now() + Duration::from_secs(1)).unwrap();
        let held = owner(&lock.path);
        let blocked = CredentialLock::acquire(dir.path(), Instant::now());
        assert!(blocked.is_err());
        assert_eq!(owner(&lock.path), held);
        drop(lock);
        assert!(!dir.path().join(".credentials.lock.d").exists());
    }

    #[test]
    fn failed_owner_publication_removes_empty_claim() {
        assert_failed_publication_cleanup(false);
    }

    #[test]
    fn failed_owner_publication_removes_partial_claim() {
        assert_failed_publication_cleanup(true);
    }

    fn assert_failed_publication_cleanup(partial: bool) {
        for kind in ["write", "breaker", "release"] {
            let dir = tempfile::tempdir().unwrap();
            let path = dir.path().join(".credentials.lock.d.breaking");
            let result = WriteClaim::acquire_with_writer(
                path.clone(),
                kind,
                Instant::now(),
                |owner_path, held| {
                    if partial {
                        fs::write(owner_path, &held.as_bytes()[..held.len() / 2])?;
                        Err(io::ErrorKind::WriteZero.into())
                    } else {
                        Err(io::ErrorKind::PermissionDenied.into())
                    }
                },
            );
            assert!(matches!(result, Err(Error::Configuration(_))));
            assert!(!path.exists(), "{kind}: failed publication left a claim");
            let claim = WriteClaim::acquire(path.clone(), kind, Instant::now()).unwrap();
            assert_eq!(owner(&path), claim.owner);
            drop(claim);
            assert!(!path.exists(), "{kind}: retry did not release its claim");
            assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 0);
        }
    }

    #[test]
    fn unknown_claims_are_not_reclaimed_by_age() {
        for marker in [
            None,
            Some("malformed"),
            Some(r#"{"host":"foreign","pid":1}"#),
        ] {
            let dir = tempfile::tempdir().unwrap();
            let path = dir.path().join(".credentials.lock.d.breaking");
            private_dir(&path).unwrap();
            if let Some(marker) = marker {
                fs::write(path.join("owner"), marker).unwrap();
            }
            #[allow(deprecated)]
            filetime::set_file_mtime(
                &path,
                filetime::FileTime::from_system_time(SystemTime::now() - Duration::from_secs(3600)),
            )
            .unwrap();
            assert!(WriteClaim::acquire_with_writer(
                path.clone(),
                "write",
                Instant::now(),
                |_, _| panic!("an existing claim must block owner publication"),
            )
            .is_err());
            assert!(path.exists());
            assert_eq!(owner(&path), marker.unwrap_or_default());
            assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
        }
    }

    #[test]
    fn paused_writer_claim_survives_stale_lock_takeover_attempt() {
        let dir = tempfile::tempdir().unwrap();
        let mut lock =
            CredentialLock::acquire(dir.path(), Instant::now() + Duration::from_secs(1)).unwrap();
        let claim = lock.claim_write("").unwrap();
        lock.stop.take();
        lock.beat.take().unwrap().join().unwrap();
        let claim_path = dir.path().join(".credentials.lock.d.breaking");
        let held = owner(&lock.path);
        let claim_owner = owner(&claim_path);
        let marker: serde_json::Value = serde_json::from_str(&claim_owner).unwrap();
        assert_eq!(marker["kind"], "write");
        assert_eq!(marker["pid"], std::process::id());
        assert_eq!(
            marker["host"],
            hostname::get().unwrap().to_string_lossy().as_ref()
        );
        assert_ne!(
            marker["nonce"],
            serde_json::from_str::<serde_json::Value>(&held).unwrap()["nonce"]
        );
        for path in [&lock.path, &claim_path] {
            #[allow(deprecated)]
            filetime::set_file_mtime(
                path,
                filetime::FileTime::from_system_time(SystemTime::now() - Duration::from_secs(61)),
            )
            .unwrap();
        }
        let contender =
            CredentialLock::acquire(dir.path(), Instant::now() + Duration::from_millis(100));
        assert!(contender.is_err(), "a paused writer must retain exclusion");
        assert_eq!(owner(&lock.path), held);
        assert_eq!(owner(&claim_path), claim_owner);
        assert!(!claim_owner.is_empty(), "a claim must record its owner");
        // The writer resumes while the claim still excludes replacement writers.
        fs::write(dir.path().join("snapshot"), "resumed writer").unwrap();
        assert_eq!(
            fs::read_to_string(dir.path().join("snapshot")).unwrap(),
            "resumed writer"
        );
        drop(claim);
        assert!(!claim_path.exists());
        drop(lock);
        assert!(!dir.path().join(".credentials.lock.d").exists());
    }

    #[test]
    fn old_claim_cleanup_leaves_a_successor_marker() {
        let dir = tempfile::tempdir().unwrap();
        let lock =
            CredentialLock::acquire(dir.path(), Instant::now() + Duration::from_secs(1)).unwrap();
        let claim = lock.claim_write("").unwrap();
        let path = dir.path().join(".credentials.lock.d.breaking");
        fs::remove_dir_all(&path).unwrap();
        private_dir(&path).unwrap();
        fs::write(path.join("owner"), "successor").unwrap();
        let line = "loom login --server https://loom.example --profile team";
        assert_eq!(
            lock.validate_write(&claim, line).unwrap_err().to_string(),
            format!(
                "invalid client configuration: credentials lock ownership was lost; \
                 run `{line}` again"
            )
        );
        drop(claim);
        assert_eq!(owner(&path), "successor");
        fs::remove_dir_all(&path).unwrap();
    }

    #[test]
    fn old_claim_cleanup_leaves_an_empty_successor() {
        let dir = tempfile::tempdir().unwrap();
        let lock =
            CredentialLock::acquire(dir.path(), Instant::now() + Duration::from_secs(1)).unwrap();
        let claim = lock.claim_write("").unwrap();
        let path = dir.path().join(".credentials.lock.d.breaking");
        fs::remove_dir_all(&path).unwrap();
        private_dir(&path).unwrap();
        assert!(lock.validate_write(&claim, "").is_err());
        drop(claim);
        assert!(path.exists(), "cleanup must not delete a successor claim");
        fs::remove_dir(&path).unwrap();
    }

    #[test]
    fn lock_timeout_is_a_retryable_credentials_error() {
        let dir = tempfile::tempdir().unwrap();
        let lock =
            CredentialLock::acquire(dir.path(), Instant::now() + Duration::from_secs(1)).unwrap();
        let held = owner(&lock.path);
        let error = match CredentialLock::acquire(dir.path(), Instant::now()) {
            Ok(_) => panic!("a live holder must block acquisition"),
            Err(error) => error,
        };
        assert!(error.retryable(), "{error:?}");
        assert!(
            matches!(
                &error,
                Error::Credentials {
                    retryable: true,
                    ..
                }
            ),
            "{error:?}"
        );
        assert_eq!(owner(&lock.path), held);
    }

    #[test]
    fn lost_owner_cannot_write_or_release_a_successor() {
        let dir = tempfile::tempdir().unwrap();
        let first =
            CredentialLock::acquire(dir.path(), Instant::now() + Duration::from_secs(1)).unwrap();
        remove(&first.path).unwrap();
        let second =
            CredentialLock::acquire(dir.path(), Instant::now() + Duration::from_secs(1)).unwrap();
        let held = owner(&second.path);
        assert!(first.claim_write("").is_err());
        drop(first);
        assert_eq!(owner(&second.path), held);
        drop(second);
        assert!(!dir.path().join(".credentials.lock.d").exists());
    }

    #[test]
    fn stale_foreign_lock_is_removed_under_breaker_claim() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join(".credentials.lock.d");
        private_dir(&path).unwrap();
        fs::write(
            path.join("owner"),
            r#"{"pid":123,"host":"foreign","time":0}"#,
        )
        .unwrap();
        #[allow(deprecated)]
        filetime::set_file_mtime(
            &path,
            filetime::FileTime::from_system_time(SystemTime::now() - Duration::from_secs(61)),
        )
        .unwrap();
        let lock =
            CredentialLock::acquire(dir.path(), Instant::now() + Duration::from_secs(1)).unwrap();
        assert_ne!(owner(&path), r#"{"pid":123,"host":"foreign","time":0}"#);
        drop(lock);
        assert!(!path.exists());
        assert!(!dir.path().join(".credentials.lock.d.breaking").exists());
    }
}
