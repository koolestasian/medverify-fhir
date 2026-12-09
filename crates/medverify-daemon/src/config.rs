//! Daemon configuration, read once at start. Relative paths resolve against the file's folder.

use crate::diagnostics::{Level, LevelError};
use ed25519_dalek::SigningKey;
use serde::Deserialize;
use sha2::{Digest, Sha256};
use std::fmt;
use std::fs;
use std::io::Read;
use std::net::SocketAddr;
use std::path::{Path, PathBuf};
use zeroize::Zeroizing;

pub const DEFAULT_MAX_REQUEST_BYTES: usize = 1 << 20;

#[derive(Debug)]
pub enum ConfigError {
    Read,
    Syntax,
    Listen,
    ProhibitedLevel,
    Level,
    Token,
    RequestLimit,
    Key,
    KeyPermissions,
    /// The key file's path or owner is not private to the daemon's user.
    KeyPrivacy(String),
    KeySource,
    Quarter,
}

impl fmt::Display for ConfigError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(match self {
            Self::KeyPrivacy(reason) => reason,
            Self::Read => "could not read the configuration file",
            Self::Syntax => "invalid configuration: unknown, missing or mistyped setting",
            Self::Listen => "listen must be tcp:<loopback address>:<port>, or unix:<path> on Unix",
            Self::ProhibitedLevel => "diagnostic level L4 is prohibited",
            Self::Level => "diagnostic_level must be L0, L1, L2 or L3",
            Self::Token => "runner_token_sha256 must be 64 lowercase hexadecimal characters",
            Self::RequestLimit => "max_request_bytes must be between 1024 and 8388608",
            Self::Key => "the signing key file must hold 64 lowercase hexadecimal characters",
            Self::KeyPermissions => "the signing key file must not be readable by group or others",
            Self::KeySource => {
                "signing_key must be \"stdin\", or \"file:<path>\" on Unix where file modes are checked"
            }
            Self::Quarter => "quarter must name a pinned catalog quarter, such as 2026q4",
        })
    }
}

impl std::error::Error for ConfigError {}

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum Listen {
    Tcp(SocketAddr),
    #[cfg(unix)]
    Unix(PathBuf),
}

/// Where the Ed25519 seed comes from. Standard input leaves no key at rest; a file is accepted
/// only where the daemon can check that no other user can read it.
#[derive(Clone, Debug, Eq, PartialEq)]
pub enum KeySource {
    Stdin,
    #[cfg(unix)]
    File(PathBuf),
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Raw {
    listen: String,
    signing_key: String,
    quarter: String,
    runner_token_sha256: String,
    index_dir: PathBuf,
    icd10_set: PathBuf,
    audit_dir: PathBuf,
    diagnostic_level: Option<String>,
    max_request_bytes: Option<usize>,
}

pub struct Config {
    pub listen: Listen,
    pub signing_key: KeySource,
    pub quarter: String,
    pub runner_token_sha256: [u8; 32],
    pub index_dir: PathBuf,
    pub icd10_set: PathBuf,
    pub audit_dir: PathBuf,
    pub level: Level,
    pub max_request_bytes: usize,
}

fn parse_listen(value: &str, base: &Path) -> Result<Listen, ConfigError> {
    if let Some(address) = value.strip_prefix("tcp:") {
        let address: SocketAddr = address.parse().map_err(|_| ConfigError::Listen)?;
        // The verifier is reachable from this machine only.
        return address
            .ip()
            .is_loopback()
            .then_some(Listen::Tcp(address))
            .ok_or(ConfigError::Listen);
    }
    #[cfg(unix)]
    if let Some(path) = value.strip_prefix("unix:") {
        if !path.is_empty() {
            return Ok(Listen::Unix(base.join(path)));
        }
    }
    let _ = base;
    Err(ConfigError::Listen)
}

impl Config {
    pub fn load(path: &Path) -> Result<Self, ConfigError> {
        let text = fs::read_to_string(path).map_err(|_| ConfigError::Read)?;
        Self::parse(&text, path.parent().unwrap_or(Path::new(".")))
    }

    pub fn parse(text: &str, base: &Path) -> Result<Self, ConfigError> {
        let raw: Raw = toml::from_str(text).map_err(|_| ConfigError::Syntax)?;
        let level = match raw.diagnostic_level.as_deref() {
            None => Level::DEFAULT,
            Some(value) => Level::parse(value).map_err(|error| match error {
                LevelError::Prohibited => ConfigError::ProhibitedLevel,
                LevelError::Unknown => ConfigError::Level,
            })?,
        };
        let token = raw.runner_token_sha256.as_bytes();
        if token.len() != 64 || !token.iter().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')) {
            return Err(ConfigError::Token);
        }
        let mut runner_token_sha256 = [0; 32];
        hex::decode_to_slice(token, &mut runner_token_sha256).map_err(|_| ConfigError::Token)?;
        let max_request_bytes = raw.max_request_bytes.unwrap_or(DEFAULT_MAX_REQUEST_BYTES);
        if !(1024..=8 << 20).contains(&max_request_bytes) {
            return Err(ConfigError::RequestLimit);
        }
        let signing_key = match raw.signing_key.as_str() {
            "stdin" => KeySource::Stdin,
            #[cfg(unix)]
            other if other.len() > 5 && other.starts_with("file:") => {
                KeySource::File(base.join(&other[5..]))
            }
            _ => return Err(ConfigError::KeySource),
        };
        if !medverify_core::receipt::eval::valid_quarter(&raw.quarter)
            || !crate::engine::pinned_quarters().contains(&raw.quarter)
        {
            return Err(ConfigError::Quarter);
        }
        Ok(Self {
            listen: parse_listen(&raw.listen, base)?,
            signing_key,
            quarter: raw.quarter,
            runner_token_sha256,
            index_dir: base.join(raw.index_dir),
            icd10_set: base.join(raw.icd10_set),
            audit_dir: base.join(raw.audit_dir),
            level,
            max_request_bytes,
        })
    }

    /// Read the Ed25519 seed. The key stays in this process; nothing it serves contains it.
    pub fn signing_key(&self) -> Result<SigningKey, ConfigError> {
        let mut text = Zeroizing::new(Vec::with_capacity(67));
        match &self.signing_key {
            KeySource::Stdin => std::io::stdin()
                .lock()
                .take(67)
                .read_to_end(&mut text)
                .map_err(|_| ConfigError::Key)?,
            #[cfg(unix)]
            KeySource::File(path) => {
                use crate::audit::unix::{self, PathError};
                let refusal = |error: PathError| match error {
                    PathError::Io(_) => ConfigError::Key,
                    PathError::Mode => ConfigError::KeyPermissions,
                    other => ConfigError::KeyPrivacy(other.describe("the signing key file")),
                };
                // The path is checked without following links, then the opened file must be
                // the object that was checked.
                let checked = unix::check(path, unix::Kind::File).map_err(refusal)?;
                let mut file = fs::File::open(path).map_err(|_| ConfigError::Key)?;
                let opened = file.metadata().map_err(|_| ConfigError::Key)?;
                unix::same_private_file(&checked, &opened).map_err(refusal)?;
                file.by_ref()
                    .take(67)
                    .read_to_end(&mut text)
                    .map_err(|_| ConfigError::Key)?
            }
        };
        let body = text
            .strip_suffix(b"\r\n")
            .or_else(|| text.strip_suffix(b"\n"))
            .unwrap_or(&text);
        if body.len() != 64 || !body.iter().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')) {
            return Err(ConfigError::Key);
        }
        let mut seed = Zeroizing::new([0; 32]);
        hex::decode_to_slice(body, seed.as_mut()).map_err(|_| ConfigError::Key)?;
        Ok(SigningKey::from_bytes(&seed))
    }

    pub fn token_matches(&self, token: &[u8]) -> bool {
        let digest: [u8; 32] = Sha256::digest(token).into();
        // Compare every byte so the time taken does not depend on where they differ.
        digest
            .iter()
            .zip(self.runner_token_sha256)
            .fold(0, |acc, (a, b)| acc | (a ^ b))
            == 0
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn config(extra: &str) -> String {
        format!(
            "listen = \"tcp:127.0.0.1:0\"\nsigning_key = \"stdin\"\nquarter = \"2026q4\"\nrunner_token_sha256 = \"{}\"\nindex_dir = \"index\"\nicd10_set = \"icd10.bin\"\naudit_dir = \"audit\"\n{extra}",
            "0".repeat(64)
        )
    }

    #[test]
    fn level_defaults_to_l2_and_l4_is_rejected() {
        let base = Path::new(".");
        assert_eq!(Config::parse(&config(""), base).unwrap().level, Level::L2);
        for level in ["L0", "L1", "L2", "L3"] {
            let text = config(&format!("diagnostic_level = \"{level}\""));
            assert_eq!(Config::parse(&text, base).unwrap().level.as_str(), level);
        }
        let text = config("diagnostic_level = \"L4\"");
        assert!(matches!(
            Config::parse(&text, base),
            Err(ConfigError::ProhibitedLevel)
        ));
        let text = config("diagnostic_level = \"verbose\"");
        assert!(matches!(
            Config::parse(&text, base),
            Err(ConfigError::Level)
        ));
    }

    #[test]
    fn key_source_and_quarter_are_checked() {
        let base = Path::new(".");
        let text = config("").replace("signing_key = \"stdin\"", "signing_key = \"file:key\"");
        #[cfg(unix)]
        assert!(Config::parse(&text, base).is_ok());
        // Windows cannot check a key file's ACL, so only standard input is accepted there.
        #[cfg(not(unix))]
        assert!(matches!(
            Config::parse(&text, base),
            Err(ConfigError::KeySource)
        ));
        for source in ["key", "file:", "env:KEY"] {
            let text = config("").replace("stdin", source);
            assert!(matches!(
                Config::parse(&text, base),
                Err(ConfigError::KeySource)
            ));
        }
        for quarter in ["2026q1", "2026Q4", "q4", "2027q1"] {
            let text = config("").replace("2026q4", quarter);
            assert!(matches!(
                Config::parse(&text, base),
                Err(ConfigError::Quarter)
            ));
        }
        assert!(Config::parse(&config("").replace("2026q4", "2026q3"), base).is_ok());
    }

    /// Regression: only the key file's mode was checked, so a link to it, or a key in a
    /// directory another account could write, was accepted.
    #[cfg(unix)]
    #[test]
    fn key_files_must_be_private_files_on_a_private_path() {
        use std::os::unix::fs::{symlink, PermissionsExt};
        let directory = tempfile::tempdir().unwrap();
        let base = &directory.path().canonicalize().unwrap();
        let mode = |path: &Path, mode: u32| {
            fs::set_permissions(path, fs::Permissions::from_mode(mode)).unwrap();
        };
        let key = |path: &Path| {
            let text = config("").replace(
                "signing_key = \"stdin\"",
                &format!("signing_key = \"file:{}\"", path.display()),
            );
            Config::parse(&text, base)
                .unwrap()
                .signing_key()
                .map(|_| ())
        };
        let file = base.join("signing.key");
        fs::write(&file, format!("{}\n", "ab".repeat(32))).unwrap();
        mode(&file, 0o600);
        key(&file).unwrap();

        let link = base.join("link.key");
        symlink(&file, &link).unwrap();
        assert!(
            matches!(key(&link), Err(ConfigError::KeyPrivacy(ref reason)) if reason.contains("symbolic link")),
            "{:?}",
            key(&link)
        );
        mode(&file, 0o640);
        assert!(matches!(key(&file), Err(ConfigError::KeyPermissions)));
        mode(&file, 0o600);

        let shared = base.join("shared");
        fs::create_dir(&shared).unwrap();
        mode(&shared, 0o777);
        let exposed = shared.join("signing.key");
        fs::copy(&file, &exposed).unwrap();
        mode(&exposed, 0o600);
        assert!(
            matches!(key(&exposed), Err(ConfigError::KeyPrivacy(ref reason)) if reason.contains("renamed or replaced")),
            "{:?}",
            key(&exposed)
        );
        // A directory is not a key file.
        mode(&shared, 0o700);
        assert!(matches!(key(&shared), Err(ConfigError::KeyPrivacy(_))));
    }

    #[test]
    fn listen_is_loopback_only_and_unknown_settings_fail() {
        let base = Path::new(".");
        for listen in [
            "tcp:0.0.0.0:80",
            "tcp:192.168.1.2:80",
            "tcp:localhost:80",
            "http://x",
        ] {
            let text = config("").replace("tcp:127.0.0.1:0", listen);
            assert!(matches!(
                Config::parse(&text, base),
                Err(ConfigError::Listen)
            ));
        }
        let text = config("").replace("tcp:127.0.0.1:0", "tcp:[::1]:9");
        assert!(Config::parse(&text, base).is_ok());
        assert!(matches!(
            Config::parse(&config("task_id = \"t1\""), base),
            Err(ConfigError::Syntax)
        ));
        assert!(matches!(
            Config::parse(&config("max_request_bytes = 10"), base),
            Err(ConfigError::RequestLimit)
        ));
    }
}
