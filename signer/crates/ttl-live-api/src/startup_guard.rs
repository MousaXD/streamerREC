//! Single-use startup admission for the isolated broker.
//! A separate durable, private state mount is required. This is deliberately
//! more conservative than a retryable boot policy: even a clean shutdown or
//! an interrupted attempt must not permit another automatic guest bootstrap.
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU8, Ordering};
use std::sync::Arc;

pub const STATE_DIR: &str = "/signer-state";
const PERMIT: &str = "startup-permit";
const SPENT: &str = "startup-attempted";
const PERMIT_BYTES: &[u8] = b"streamrec-isolated-startup-v1\n";
const SPENT_BYTES: &[u8] = b"startup-attempted-v1\n";
const BLOCKED: &str = "runtime-blocked";
const IDLE: u8 = 0;
const ACTIVE: u8 = 1;
const STOPPED: u8 = 2;

fn denied() -> io::Error {
    io::Error::new(io::ErrorKind::PermissionDenied, "Startup admission blocked")
}

fn validate_directory(dir: &Path) -> io::Result<()> {
    let metadata = fs::symlink_metadata(dir)?;
    if !metadata.is_dir() || dir.canonicalize()? != dir {
        return Err(denied());
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        if metadata.permissions().mode() & 0o077 != 0 {
            return Err(denied());
        }
    }
    Ok(())
}

fn require_absent(path: &Path) -> io::Result<()> {
    match fs::symlink_metadata(path) {
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(()),
        Err(error) => Err(error),
        Ok(_) => Err(denied()),
    }
}

fn require_contents(path: &Path, expected: &[u8]) -> io::Result<()> {
    let metadata = fs::symlink_metadata(path)?;
    if !metadata.is_file() || metadata.len() != expected.len() as u64 {
        return Err(denied());
    }
    let mut contents = Vec::new();
    File::open(path)?
        .take(expected.len() as u64 + 1)
        .read_to_end(&mut contents)?;
    if contents != expected {
        return Err(denied());
    }
    Ok(())
}

/// Consume an explicitly provisioned non-secret permit on a trusted,
/// persistent filesystem. Neither spent nor refusal markers may be reset.
pub fn consume_startup_permit(dir: &Path) -> io::Result<()> {
    validate_directory(dir)?;
    require_absent(&dir.join(BLOCKED))?;
    require_contents(&dir.join(PERMIT), PERMIT_BYTES)?;
    // Flush the provisioning directory before creating the attempt marker.
    // create_new is atomic across concurrent starts and refuses existing
    // files, directories and symlinks. The caller must not begin any
    // provider I/O unless both the file and directory sync succeed.
    let directory = File::open(dir)?;
    directory.sync_all()?;
    let mut options = OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let mut spent = options.open(dir.join(SPENT))?;
    spent.write_all(SPENT_BYTES)?;
    spent.sync_all()?;
    directory.sync_all()?;
    Ok(())
}

/// Only fixed, non-sensitive classifications are written to disk. An ambiguous
/// end is not evidence of provider refusal but is equally terminal.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum BlockReason {
    ExplicitRefusal,
    Uncertain,
}

impl BlockReason {
    fn bytes(self) -> &'static [u8] {
        match self {
            Self::ExplicitRefusal => b"runtime-blocked-v1:explicit-refusal\n",
            Self::Uncertain => b"runtime-blocked-v1:uncertain\n",
        }
    }
}

#[derive(Debug, PartialEq, Eq)]
pub enum AdmissionError {
    Busy,
    Blocked,
}

/// Exactly one provider operation (including its entire stream) is admitted
/// at once. The single-use startup marker remains spent even if writing the
/// runtime marker fails or the process is killed before it can persist.
pub struct RuntimeGate {
    dir: PathBuf,
    state: AtomicU8,
}

impl RuntimeGate {
    pub fn start(dir: &Path) -> io::Result<Arc<Self>> {
        consume_startup_permit(dir)?;
        Ok(Arc::new(Self {
            dir: dir.to_owned(),
            state: AtomicU8::new(IDLE),
        }))
    }

    pub fn is_blocked(&self) -> bool {
        self.state.load(Ordering::SeqCst) == STOPPED
    }

    pub fn begin(self: &Arc<Self>) -> Result<Attempt, AdmissionError> {
        match self
            .state
            .compare_exchange(IDLE, ACTIVE, Ordering::SeqCst, Ordering::SeqCst)
        {
            Ok(_) => {}
            Err(ACTIVE) => return Err(AdmissionError::Busy),
            Err(_) => return Err(AdmissionError::Blocked),
        }
        // Do not admit an operation if the trusted state mount is missing,
        // damaged, or already contains any form of refusal marker.
        if validate_directory(&self.dir)
            .and_then(|_| require_contents(&self.dir.join(SPENT), SPENT_BYTES))
            .and_then(|_| require_absent(&self.dir.join(BLOCKED)))
            .is_err()
        {
            self.block(BlockReason::Uncertain);
            return Err(AdmissionError::Blocked);
        }
        Ok(Attempt {
            gate: self.clone(),
            armed: true,
            established: false,
        })
    }

    pub fn block(&self, reason: BlockReason) {
        // Close admission before attempting disk I/O; never reopen on failure.
        if self.state.swap(STOPPED, Ordering::SeqCst) == STOPPED {
            return;
        }
        if self.persist_block(reason).is_err() {
            eprintln!("Isolated broker blocked; runtime marker persistence failed");
        }
    }

    fn persist_block(&self, reason: BlockReason) -> io::Result<()> {
        validate_directory(&self.dir)?;
        let directory = File::open(&self.dir)?;
        let mut options = OpenOptions::new();
        options.write(true).create_new(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600);
        }
        let mut marker = options.open(self.dir.join(BLOCKED))?;
        marker.write_all(reason.bytes())?;
        marker.sync_all()?;
        directory.sync_all()
    }
}

/// Incomplete admission is uncertain. After a validated first batch, normal
/// downstream cancellation is benign; upstream failures must explicitly block.
pub struct Attempt {
    gate: Arc<RuntimeGate>,
    armed: bool,
    established: bool,
}

impl Attempt {
    pub fn mark_established(&mut self) {
        self.established = true;
    }

    pub fn finish_benign(mut self) {
        self.armed = false;
        self.release();
    }

    fn release(&self) {
        let _ = self
            .gate
            .state
            .compare_exchange(ACTIVE, IDLE, Ordering::SeqCst, Ordering::SeqCst);
    }

    pub fn block(mut self, reason: BlockReason) {
        self.gate.block(reason);
        self.armed = false;
    }
}

impl Drop for Attempt {
    fn drop(&mut self) {
        if self.armed {
            if self.established {
                self.release();
            } else {
                self.gate.block(BlockReason::Uncertain);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    // The std-only test harness supplies a new ignored fixture root; no
    // provider, production marker or credential is ever read or modified.
    fn fixture(name: &str) -> std::path::PathBuf {
        let root = std::env::var_os("SIGNER_POLICY_FIXTURES").expect("disposable fixture root");
        let dir = std::path::PathBuf::from(root)
            .canonicalize()
            .unwrap()
            .join(name);
        fs::create_dir(&dir).unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(&dir, fs::Permissions::from_mode(0o700)).unwrap();
        }
        dir
    }

    #[test]
    fn single_use_survives_new_invocation_and_concurrent_start() {
        let dir = fixture("single-use");
        fs::write(dir.join(PERMIT), PERMIT_BYTES).unwrap();
        let other = dir.clone();
        let a = std::thread::spawn(move || consume_startup_permit(&other));
        let b = consume_startup_permit(&dir);
        assert_ne!(a.join().unwrap().is_ok(), b.is_ok());
        assert!(consume_startup_permit(&dir).is_err());
        assert_eq!(
            fs::read(dir.join(SPENT)).unwrap(),
            b"startup-attempted-v1\n"
        );
    }

    #[test]
    fn missing_invalid_and_partial_state_fail_closed() {
        let dir = fixture("invalid");
        assert!(consume_startup_permit(&dir).is_err());
        fs::write(dir.join(PERMIT), b"invalid").unwrap();
        assert!(consume_startup_permit(&dir).is_err());
        fs::write(dir.join(PERMIT), PERMIT_BYTES).unwrap();
        // A crash after exclusive creation but before the marker was
        // completely written still blocks any subsequent startup.
        File::create(dir.join(SPENT)).unwrap();
        assert!(consume_startup_permit(&dir).is_err());
        assert_eq!(fs::metadata(dir.join(SPENT)).unwrap().len(), 0);
    }

    fn runtime(name: &str) -> (PathBuf, Arc<RuntimeGate>) {
        let dir = fixture(name);
        fs::write(dir.join(PERMIT), PERMIT_BYTES).unwrap();
        let gate = RuntimeGate::start(&dir).unwrap();
        (dir, gate)
    }

    #[test]
    fn explicit_refusal_blocks_every_future_admission_and_restart() {
        let (dir, gate) = runtime("explicit-runtime-refusal");
        let attempt = gate.begin().unwrap();
        let competing = gate.clone();
        let other = std::thread::spawn(move || competing.begin().err());
        assert_eq!(other.join().unwrap(), Some(AdmissionError::Busy));
        attempt.block(BlockReason::ExplicitRefusal);
        assert!(gate.is_blocked());
        assert_eq!(gate.begin().err(), Some(AdmissionError::Blocked));
        assert_eq!(
            fs::read(dir.join(BLOCKED)).unwrap(),
            BlockReason::ExplicitRefusal.bytes()
        );
        assert!(RuntimeGate::start(&dir).is_err());
        // Even independently of the startup marker, a partial refusal
        // marker must prevent admission on the next invocation.
        let partial = fixture("partial-runtime-refusal");
        fs::write(partial.join(PERMIT), PERMIT_BYTES).unwrap();
        File::create(partial.join(BLOCKED)).unwrap();
        assert!(RuntimeGate::start(&partial).is_err());
        assert!(!partial.join(SPENT).exists());
    }

    #[test]
    fn only_benign_completion_or_established_consumer_drop_releases() {
        let (dir, gate) = runtime("benign-and-uncertain");
        gate.begin().unwrap().finish_benign();
        let mut established = gate.begin().unwrap();
        established.mark_established();
        drop(established);
        assert!(!gate.is_blocked());
        assert!(!dir.join(BLOCKED).exists());
        drop(gate.begin().unwrap());
        assert!(gate.is_blocked());
        assert_eq!(
            fs::read(dir.join(BLOCKED)).unwrap(),
            BlockReason::Uncertain.bytes()
        );
        assert_eq!(gate.begin().err(), Some(AdmissionError::Blocked));
    }

    #[test]
    fn established_upstream_failure_is_terminal() {
        let (dir, gate) = runtime("established-upstream-failure");
        let mut attempt = gate.begin().unwrap();
        attempt.mark_established();
        attempt.block(BlockReason::Uncertain);
        assert_eq!(gate.begin().err(), Some(AdmissionError::Blocked));
        assert_eq!(
            fs::read(dir.join(BLOCKED)).unwrap(),
            BlockReason::Uncertain.bytes()
        );
    }

    #[test]
    fn persistence_failure_cannot_reopen_admission() {
        let (dir, gate) = runtime("runtime-write-failure");
        let attempt = gate.begin().unwrap();
        // Existing invalid marker prevents exclusive file creation.
        fs::create_dir(dir.join(BLOCKED)).unwrap();
        attempt.block(BlockReason::ExplicitRefusal);
        assert!(gate.is_blocked());
        assert_eq!(gate.begin().err(), Some(AdmissionError::Blocked));
        assert!(dir.join(BLOCKED).is_dir());
        assert_eq!(fs::read(dir.join(SPENT)).unwrap(), SPENT_BYTES);
        assert!(RuntimeGate::start(&dir).is_err());
    }

    #[test]
    fn damaged_state_rejects_new_operations() {
        let (dir, gate) = runtime("runtime-state-damage");
        fs::write(dir.join(SPENT), b"partial").unwrap();
        assert_eq!(gate.begin().err(), Some(AdmissionError::Blocked));
        assert_eq!(
            fs::read(dir.join(BLOCKED)).unwrap(),
            BlockReason::Uncertain.bytes()
        );
    }
}
