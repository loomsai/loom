use super::*;
use std::{
    os::unix::{fs::FileTypeExt, process::CommandExt},
    process::{Child, Command, Output},
    time::Instant,
};

struct OwnedChild(Option<Child>);

impl OwnedChild {
    fn spawn(test: &str, marker: &str, fault: &str, root: &Path) -> Self {
        let stdout = std::fs::File::create(root.join("stdout")).unwrap();
        let stderr = std::fs::File::create(root.join("stderr")).unwrap();
        Self(Some(
            Command::new(std::env::current_exe().unwrap())
                .args(["--exact", test, "--test-threads=1", "--nocapture"])
                .env(marker, test)
                .env("LOOM_FILE_TEST_ROOT", root)
                .env("LOOM_FIFO_TEST_FAULT", fault)
                .stdout(stdout)
                .stderr(stderr)
                .process_group(0)
                .spawn()
                .unwrap(),
        ))
    }
}

impl Drop for OwnedChild {
    fn drop(&mut self) {
        if let Some(child) = &mut self.0 {
            // SAFETY: this group was created for this child, not inherited from the runner.
            unsafe { libc::kill(-(child.id() as libc::pid_t), libc::SIGKILL) };
            let _ = child.wait();
        }
    }
}

pub(super) fn run(test: &str, marker: &str, fault: &str, timeout: Duration) -> (Output, bool) {
    // The parent owns paths even when a child cannot unwind its FIFO or runtime.
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path().to_owned();
    let mut child = OwnedChild::spawn(test, marker, fault, &root);
    let deadline = Instant::now() + timeout;
    let timed_out = loop {
        if child.0.as_mut().unwrap().try_wait().unwrap().is_some() {
            break false;
        }
        if Instant::now() >= deadline {
            break true;
        }
        thread::sleep(Duration::from_millis(10));
    };
    let pid = child.0.as_ref().unwrap().id() as libc::pid_t;
    if timed_out {
        // SAFETY: pid names the process group created above and still owned here.
        assert_eq!(unsafe { libc::kill(-pid, libc::SIGKILL) }, 0);
    }
    let status = child.0.as_mut().unwrap().wait().unwrap();
    child.0.take();
    assert_reaped(pid);
    let output = Output {
        status,
        stdout: std::fs::read(root.join("stdout")).unwrap(),
        stderr: std::fs::read(root.join("stderr")).unwrap(),
    };
    dir.close().unwrap();
    assert!(!root.exists(), "child fixture paths survived cleanup");
    (output, timed_out)
}

fn assert_reaped(pid: libc::pid_t) {
    // SAFETY: a second wait checks that our exact child was reaped.
    assert_eq!(
        unsafe { libc::waitpid(pid, std::ptr::null_mut(), libc::WNOHANG) },
        -1
    );
    assert_eq!(
        std::io::Error::last_os_error().raw_os_error(),
        Some(libc::ECHILD)
    );
    // SAFETY: signal zero checks for surviving workers in our child's group.
    assert_eq!(unsafe { libc::kill(-pid, 0) }, -1);
    assert_eq!(
        std::io::Error::last_os_error().raw_os_error(),
        Some(libc::ESRCH)
    );
}

pub(super) fn fifo_dir() -> tempfile::TempDir {
    tempfile::tempdir_in(std::env::var_os("LOOM_FILE_TEST_ROOT").unwrap()).unwrap()
}

pub(super) fn fault() -> String {
    std::env::var("LOOM_FIFO_TEST_FAULT").unwrap_or_default()
}

pub(super) fn setup_failure() {
    if fault() == "setup-failure" {
        panic!("FIFO setup assertion after spawning workers");
    }
}

#[test]
fn parent_unwind_reaps_a_child_blocked_in_fifo_open() {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path().to_owned();
    let mut pid = 0;
    let unwind = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        let child = OwnedChild::spawn(
            "knowledge_files::asynchronous::retarget_during_read_keeps_bytes_and_uri_on_the_resolved_target",
            "LOOM_FIFO_RETARGET_CHILD",
            "absent-reader",
            &root,
        );
        pid = child.0.as_ref().unwrap().id() as libc::pid_t;
        let deadline = Instant::now() + Duration::from_secs(2);
        while !std::fs::read_to_string(root.join("stdout"))
            .unwrap()
            .contains("FIFO reader absent")
        {
            assert!(
                Instant::now() < deadline,
                "child did not reach FIFO opening"
            );
            thread::sleep(Duration::from_millis(10));
        }
        panic!("parent setup assertion");
    }));
    let panic = unwind.unwrap_err();
    assert_eq!(
        panic.downcast_ref::<&str>(),
        Some(&"parent setup assertion")
    );
    assert_reaped(pid);
    let fixture = std::fs::read_dir(&root)
        .unwrap()
        .map(Result::unwrap)
        .find(|entry| entry.file_type().unwrap().is_dir())
        .unwrap();
    assert!(fixture
        .path()
        .join("first.fifo")
        .metadata()
        .unwrap()
        .file_type()
        .is_fifo());
    dir.close().unwrap();
    assert!(!root.exists());
}

#[test]
fn fifo_failures_terminate_workers_and_remove_paths() {
    for (test, marker) in [
        (
            "knowledge_files::asynchronous::retarget_during_read_keeps_bytes_and_uri_on_the_resolved_target",
            "LOOM_FIFO_RETARGET_CHILD",
        ),
        (
            "knowledge_files::asynchronous::reading_a_file_does_not_block_the_async_executor",
            "LOOM_FIFO_EXECUTOR_CHILD",
        ),
    ] {
        for fault in ["absent-reader", "early-error", "setup-failure"] {
            let started = Instant::now();
            let (output, timed_out) = run(test, marker, fault, Duration::from_secs(2));
            assert!(started.elapsed() < Duration::from_secs(5), "{test}: {fault}");
            let stdout = String::from_utf8_lossy(&output.stdout);
            let stderr = String::from_utf8_lossy(&output.stderr);
            if fault == "early-error" && marker == "LOOM_FIFO_EXECUTOR_CHILD" {
                assert!(!timed_out, "{test}: early-error required deadline termination\n{stdout}\n{stderr}");
                assert!(output.status.success(), "{test}: {stdout}\n{stderr}");
                assert!(stdout.contains("FIFO preparation rejected"), "{stdout}\n{stderr}");
                continue;
            }
            assert!(!output.status.success(), "{test}: {fault}");
            match fault {
                "absent-reader" => {
                    assert!(timed_out, "{test}: {stdout}\n{stderr}");
                    assert!(stdout.contains("FIFO reader absent"), "{stdout}");
                }
                "early-error" => {
                    assert!(stdout.contains("FIFO preparation rejected"), "{stdout}\n{stderr}");
                }
                "setup-failure" => {
                    if marker == "LOOM_FIFO_EXECUTOR_CHILD" {
                        assert!(!timed_out, "{test}: {stdout}\n{stderr}");
                    }
                    assert!(stderr.contains("FIFO setup assertion"), "{stdout}\n{stderr}");
                }
                _ => unreachable!(),
            }
        }
    }
}
