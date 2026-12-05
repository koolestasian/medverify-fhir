//! The Unix privacy policy for the audit root, the signing key file and the socket directory,
//! matching the Windows policy in [`super::windows`]:
//!
//! - no component of the path is a symbolic link;
//! - the object itself is owned by the daemon's effective user and grants nothing to group or
//!   others;
//! - every directory above it is owned by root or that user, and cannot be written by group or
//!   others unless it is sticky and the entry below it on the path belongs to root or that user.
//!   No other account can therefore rename, replace or redirect anything on the path.
//!
//! Relative paths are resolved against the working directory, which the kernel reports without
//! symbolic links.

use std::fmt;
use std::fs::{self, Metadata};
use std::io;
use std::os::unix::fs::MetadataExt;
use std::path::{Component, Path, PathBuf};

/// What the private object must be.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Kind {
    Directory,
    File,
}

/// Why a path is not private to the daemon's user.
#[derive(Debug)]
pub enum PathError {
    Io(io::Error),
    /// The path names something other than the expected kind of object.
    Kind,
    /// A symbolic link at this path, the object's own path included.
    Link(PathBuf),
    /// The object belongs to another user.
    Owner,
    /// The object grants access to group or others.
    Mode,
    /// A directory above the object that another account could change.
    Parent(PathBuf),
}

impl PathError {
    /// The policy failure, phrased for `what` (such as "the audit directory").
    pub fn describe(&self, what: &str) -> String {
        match self {
            Self::Io(error) => format!("{what} could not be checked: {error}"),
            Self::Kind => format!("{what} is not of the expected type, or its path is not usable"),
            Self::Link(path) => format!(
                "{what} has a symbolic link on its path, which another account could redirect: {}",
                path.display()
            ),
            Self::Owner => format!("{what} must be owned by the daemon's user"),
            Self::Mode => format!("{what} must not be accessible to group or others"),
            Self::Parent(path) => format!(
                "a parent of {what} can be renamed or replaced by another account: {}",
                path.display()
            ),
        }
    }
}

impl fmt::Display for PathError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.describe("the path"))
    }
}

impl From<io::Error> for PathError {
    fn from(error: io::Error) -> Self {
        Self::Io(error)
    }
}

fn effective_uid() -> u32 {
    rustix::process::geteuid().as_raw()
}

fn trusted(uid: u32, euid: u32) -> bool {
    uid == 0 || uid == euid
}

/// The directories above an object, from `/` down, each checked not to be a symbolic link.
struct Walk {
    directories: Vec<(PathBuf, Metadata)>,
    /// The object's normalized path; `None` when a directory above it is missing.
    object: Option<PathBuf>,
}

/// Walk the directories above `path`. With `missing_ok`, the walk stops at the first missing
/// directory.
fn walk(path: &Path, missing_ok: bool) -> Result<Walk, PathError> {
    let absolute = if path.is_absolute() {
        path.to_path_buf()
    } else {
        std::env::current_dir()?.join(path)
    };
    let components: Vec<Component<'_>> = absolute.components().collect();
    let Some((Component::Normal(name), directories)) = components.split_last() else {
        return Err(PathError::Kind);
    };
    let mut current = PathBuf::new();
    let mut chain: Vec<(PathBuf, Metadata)> = Vec::new();
    for component in directories {
        match component {
            Component::RootDir => current.push(component),
            Component::CurDir => continue,
            // Every directory walked so far is real, so `..` is the one above it.
            Component::ParentDir => {
                if chain.len() > 1 {
                    chain.pop();
                    current.pop();
                }
                continue;
            }
            Component::Normal(name) => current.push(name),
            Component::Prefix(_) => return Err(PathError::Kind),
        }
        let metadata = match fs::symlink_metadata(&current) {
            Ok(metadata) => metadata,
            Err(error) if missing_ok && error.kind() == io::ErrorKind::NotFound => {
                return Ok(Walk {
                    directories: chain,
                    object: None,
                });
            }
            Err(error) => return Err(error.into()),
        };
        if metadata.file_type().is_symlink() {
            return Err(PathError::Link(current));
        }
        if !metadata.is_dir() {
            return Err(PathError::Kind);
        }
        chain.push((current.clone(), metadata));
    }
    current.push(name);
    Ok(Walk {
        directories: chain,
        object: Some(current),
    })
}

/// Each directory in `chain` must be owned by root or `euid`, and must not let group or others
/// rename or replace the entry below it: a group- or other-writable directory passes only when
/// it is sticky and that entry (the next directory, or the object, owned by `object_owner`)
/// belongs to root or `euid`.
fn check_chain(
    chain: &[(PathBuf, Metadata)],
    object_owner: u32,
    euid: u32,
) -> Result<(), PathError> {
    for (index, (directory, metadata)) in chain.iter().enumerate() {
        let below = chain
            .get(index + 1)
            .map_or(object_owner, |(_, next)| next.uid());
        let mode = metadata.mode();
        let shared = mode & 0o022 != 0;
        let sticky = mode & 0o1000 != 0;
        if !trusted(metadata.uid(), euid) || (shared && !(sticky && trusted(below, euid))) {
            return Err(PathError::Parent(directory.clone()));
        }
    }
    Ok(())
}

/// Check an existing object and every directory above it. Returns the object's metadata, read
/// without following links, so a caller that then opens it can compare identities.
pub fn check(path: &Path, kind: Kind) -> Result<Metadata, PathError> {
    let euid = effective_uid();
    let Walk {
        directories: chain,
        object,
    } = walk(path, false)?;
    let object = object.ok_or(PathError::Kind)?;
    let metadata = fs::symlink_metadata(&object)?;
    if metadata.file_type().is_symlink() {
        return Err(PathError::Link(object));
    }
    let expected = match kind {
        Kind::Directory => metadata.is_dir(),
        Kind::File => metadata.is_file(),
    };
    if !expected {
        return Err(PathError::Kind);
    }
    if metadata.uid() != euid {
        return Err(PathError::Owner);
    }
    if metadata.mode() & 0o077 != 0 {
        return Err(PathError::Mode);
    }
    check_chain(&chain, metadata.uid(), euid)?;
    Ok(metadata)
}

/// For a directory the daemon will create: every existing directory above it must pass, as if
/// the daemon's user already owned what lies below. An existing object gets [`check`].
pub fn check_creatable(path: &Path) -> Result<(), PathError> {
    let euid = effective_uid();
    let Walk {
        directories: chain,
        object,
    } = walk(path, true)?;
    match object {
        Some(object) if fs::symlink_metadata(&object).is_ok() => {
            check(path, Kind::Directory).map(|_| ())
        }
        _ => check_chain(&chain, euid, euid),
    }
}

/// Whether `opened`, the metadata of a file handle, is the object `checked` described when its
/// path was checked, and is still private.
pub fn same_private_file(checked: &Metadata, opened: &Metadata) -> Result<(), PathError> {
    if (checked.dev(), checked.ino()) != (opened.dev(), opened.ino()) || !opened.is_file() {
        return Err(PathError::Kind);
    }
    if opened.uid() != effective_uid() {
        return Err(PathError::Owner);
    }
    if opened.mode() & 0o077 != 0 {
        return Err(PathError::Mode);
    }
    Ok(())
}
