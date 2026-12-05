//! Trusted audit storage.
//!
//! Every verdict is published as one directory, `<receipt_sha256>/`, holding `receipt.cose` (the
//! signed receipt) and `opening.json` (its commitment openings). The directory name is the
//! visibility boundary: readers consider only entries whose name is 64 lowercase hexadecimal
//! characters, and such a directory always holds both files. A pair is written and flushed in a
//! private staging directory beside the published ones, `.staging-<random>`, and published with a
//! single rename that never replaces an existing entry. A failure before that rename leaves no
//! published record. A process that dies while staging leaves a staging directory that readers
//! ignore and later publications never reuse.
//!
//! The audit root must be private to the daemon's account, because openings hold the nonces and
//! the full requests. On Unix the root must be owned by the daemon's effective user with mode
//! 0700, no symbolic link may lie on its path, and no directory above it may let another account
//! rename or replace what lies below; records are 0700 directories of 0600 files. See [`unix`].
//! On Windows the owner and DACL of the root, of its parents, of every staging directory and of
//! every file are checked against this account, LocalSystem, BUILTIN\Administrators and
//! TrustedInstaller before anything is written; see [`windows`].

use std::fs;
use std::io::{self, Write};
use std::path::{Path, PathBuf};

#[cfg(unix)]
pub mod unix;
#[cfg(windows)]
pub mod windows;

pub const RECEIPT_FILE: &str = "receipt.cose";
pub const OPENING_FILE: &str = "opening.json";
const STAGING_PREFIX: &str = ".staging-";

/// Whether `name` is a published record's name: a receipt SHA-256 in lowercase hexadecimal.
pub fn is_record_name(name: &str) -> bool {
    name.len() == 64 && name.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

/// Create the audit root if it is missing, privately from creation, then check it. An existing
/// root is checked and never modified.
pub fn prepare_root(path: &Path) -> io::Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        // Nothing is created below a directory another account could change.
        unix::check_creatable(path).map_err(|error| unix_refusal(error, "the audit directory"))?;
        if fs::symlink_metadata(path).is_err() {
            fs::DirBuilder::new()
                .recursive(true)
                .mode(0o700)
                .create(path)?;
        }
        unix::check(path, unix::Kind::Directory)
            .map(|_| ())
            .map_err(|error| unix_refusal(error, "the audit directory"))
    }
    #[cfg(windows)]
    {
        windows::prepare_root(path)
    }
}

/// The same policy as [`prepare_root`] without changing anything: an existing root must pass,
/// and a missing one must be creatable privately. Used by `check-config`.
pub fn check_root(path: &Path) -> io::Result<()> {
    #[cfg(unix)]
    {
        unix::check_creatable(path).map_err(|error| unix_refusal(error, "the audit directory"))
    }
    #[cfg(windows)]
    {
        windows::check_root(path)
    }
}

#[cfg(unix)]
pub(crate) fn unix_refusal(error: unix::PathError, what: &str) -> io::Error {
    match error {
        unix::PathError::Io(error) => error,
        refused => io::Error::new(io::ErrorKind::PermissionDenied, refused.describe(what)),
    }
}

/// Points in [`publish_with`] where a test can stop publication.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Step {
    StagingCreated,
    ReceiptStaged,
    OpeningStaged,
    BeforeRename,
}

/// What a test seam does at a [`Step`].
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Fault {
    /// Fail as a storage error would, with the usual cleanup.
    Fail,
    /// Stop without cleanup, as if the process had died at that point.
    Abandon,
}

/// Publish one record. Success means both files are flushed and visible under
/// `<receipt_sha256>/`; any error before the final rename leaves nothing published.
pub fn publish(root: &Path, receipt_id: &str, receipt: &[u8], opening: &[u8]) -> io::Result<()> {
    publish_with(root, receipt_id, receipt, opening, &mut |_| None)
}

/// [`publish`] with a test seam called at each [`Step`]. The daemon always uses [`publish`];
/// nothing in its configuration or requests reaches the seam.
#[doc(hidden)]
pub fn publish_with(
    root: &Path,
    receipt_id: &str,
    receipt: &[u8],
    opening: &[u8],
    seam: &mut dyn FnMut(Step) -> Option<Fault>,
) -> io::Result<()> {
    if !is_record_name(receipt_id) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid receipt identifier",
        ));
    }
    let target = root.join(receipt_id);
    if fs::symlink_metadata(&target).is_ok() {
        return Err(io::Error::new(
            io::ErrorKind::AlreadyExists,
            "the record already exists",
        ));
    }
    let mut random = [0; 16];
    getrandom::fill(&mut random).map_err(|_| io::Error::other("no randomness"))?;
    let staging = root.join(format!("{STAGING_PREFIX}{}", hex::encode(random)));
    create_private_dir(&staging)?;
    let mut abandoned = false;
    let mut step = |at: Step| match seam(at) {
        None => Ok(()),
        Some(fault) => {
            abandoned = fault == Fault::Abandon;
            Err(io::Error::other("injected storage failure"))
        }
    };
    let staged = (|| {
        step(Step::StagingCreated)?;
        write_private_file(&staging.join(RECEIPT_FILE), receipt)?;
        step(Step::ReceiptStaged)?;
        write_private_file(&staging.join(OPENING_FILE), opening)?;
        step(Step::OpeningStaged)?;
        sync_dir(&staging)?;
        step(Step::BeforeRename)?;
        rename_new(&staging, &target)
    })();
    if let Err(error) = staged {
        if !abandoned {
            let _ = fs::remove_dir_all(&staging);
        }
        return Err(error);
    }
    // The record is visible; make its directory entry durable before reporting success.
    sync_dir(root)
}

/// Read a published record: `None` when it is not published, an error when a published
/// directory is malformed. Staging directories and other entries are never records.
pub fn read_record(root: &Path, receipt_id: &str) -> io::Result<Option<(Vec<u8>, Vec<u8>)>> {
    if !is_record_name(receipt_id) {
        return Ok(None);
    }
    let directory = root.join(receipt_id);
    match fs::symlink_metadata(&directory) {
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(error),
        Ok(metadata) if !metadata.is_dir() => {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "a record entry is not a directory",
            ))
        }
        Ok(_) => {}
    }
    Ok(Some((
        fs::read(directory.join(RECEIPT_FILE))?,
        fs::read(directory.join(OPENING_FILE))?,
    )))
}

/// The names of all published records, sorted.
pub fn published(root: &Path) -> io::Result<Vec<String>> {
    let mut names = Vec::new();
    for entry in fs::read_dir(root)? {
        let entry = entry?;
        if let Some(name) = entry.file_name().to_str() {
            if is_record_name(name) && entry.file_type()?.is_dir() {
                names.push(name.to_owned());
            }
        }
    }
    names.sort_unstable();
    Ok(names)
}

fn create_private_dir(path: &Path) -> io::Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        fs::DirBuilder::new().mode(0o700).create(path)
    }
    #[cfg(windows)]
    {
        fs::create_dir(path)?;
        // The directory inherits the root's DACL; check what it actually received.
        windows::check_private_dir(path).inspect_err(|_| {
            let _ = fs::remove_dir(path);
        })
    }
}

fn write_private_file(path: &PathBuf, bytes: &[u8]) -> io::Result<()> {
    let mut options = fs::OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
    let mut file = options.open(path)?;
    // Check the file's inherited permissions before any secret is written to it.
    #[cfg(windows)]
    windows::check_private_file(&file)?;
    file.write_all(bytes)?;
    file.sync_all()
}

/// Flush a directory's entries. On Windows this is FlushFileBuffers on a directory handle opened
/// for writing, which NTFS supports.
fn sync_dir(path: &Path) -> io::Result<()> {
    #[cfg(unix)]
    {
        fs::File::open(path)?.sync_all()
    }
    #[cfg(windows)]
    {
        windows::sync_dir(path)
    }
}

/// Move `from` to `to`, failing rather than replacing anything at `to`.
fn rename_new(from: &Path, to: &Path) -> io::Result<()> {
    #[cfg(target_os = "linux")]
    {
        use rustix::fs::{renameat_with, RenameFlags, CWD};
        renameat_with(CWD, from, CWD, to, RenameFlags::NOREPLACE).map_err(io::Error::from)
    }
    #[cfg(all(unix, not(target_os = "linux")))]
    {
        // POSIX rename replaces only an empty directory, and a published record never is one.
        fs::rename(from, to)
    }
    #[cfg(windows)]
    {
        windows::rename_new(from, to)
    }
}
