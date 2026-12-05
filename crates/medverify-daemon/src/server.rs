//! A minimal HTTP/1.1 endpoint: `POST /v1/check` and `GET /v1/health`, one request per
//! connection. Every failure ends in an error status with an enumerated reason; no path ever
//! returns a pass it could not sign and record.
//!
//! Connections are served concurrently, up to [`MAX_CONNECTIONS`]; a connection beyond that is
//! closed unanswered. Each request has whole-request deadlines rather than per-read timeouts:
//! its head must arrive within [`HEAD_DEADLINE`] of the connection being accepted, and the whole
//! request within [`REQUEST_DEADLINE`]. A slow client therefore holds one connection slot for at
//! most those times and never delays another client.

use crate::config::{Config, Listen};
use crate::diagnostics::{self, Domain, Level, LevelError, Violation};
use crate::engine::{Bindings, ClaimBinding, Engine};
use ed25519_dalek::SigningKey;
use medverify_core::fhir_pas::parse_json;
use medverify_core::receipt::eval::{
    eval_commitment, eval_commitment_bytes, sign_eval, valid_token, EvalOutcome, EvalPayload,
    EVAL_SCHEMA_VERSION, MAX_SAFE_INTEGER,
};
use medverify_core::receipt::SecretNonce;
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
#[cfg(unix)]
use std::fs;
use std::io::{self, BufRead, BufReader, Read, Write};
#[cfg(unix)]
use std::path::Path;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::{Duration, Instant};

pub const API: &str = "medverify.check/v1";
const MAX_HEAD_BYTES: usize = 16 * 1024;
/// From accepting a connection to the end of the request head.
pub const HEAD_DEADLINE: Duration = Duration::from_secs(5);
/// From accepting a connection to the end of the request body.
pub const REQUEST_DEADLINE: Duration = Duration::from_secs(30);
const WRITE_TIMEOUT: Duration = Duration::from_secs(30);
/// Connections served at once.
pub const MAX_CONNECTIONS: usize = 32;
const MAX_DISCARD_BYTES: usize = 64 << 20;

/// A stream whose read timeout can be set, so reads can share one deadline.
pub trait ReadTimeout {
    fn set_read_timeout(&self, timeout: Option<Duration>) -> io::Result<()>;
}

impl ReadTimeout for std::net::TcpStream {
    fn set_read_timeout(&self, timeout: Option<Duration>) -> io::Result<()> {
        std::net::TcpStream::set_read_timeout(self, timeout)
    }
}

#[cfg(unix)]
impl ReadTimeout for std::os::unix::net::UnixStream {
    fn set_read_timeout(&self, timeout: Option<Duration>) -> io::Result<()> {
        std::os::unix::net::UnixStream::set_read_timeout(self, timeout)
    }
}

/// A request source that is told when the head has been read, so the body can be read against
/// the later deadline.
trait Phases: Read {
    fn head_complete(&mut self) {}
}

impl Phases for &[u8] {}

/// Reads from `stream` that fail once `until` has passed, however the bytes are paced: before
/// each read the timeout is set to the time left. `until` starts at the head deadline and moves
/// to `request_until`, the whole-request deadline, when the head is complete.
struct Deadline<'a, S> {
    stream: &'a mut S,
    until: Instant,
    request_until: Instant,
}

impl<'a, S> Deadline<'a, S> {
    fn new(stream: &'a mut S, accepted: Instant, head: Duration, request: Duration) -> Self {
        Self {
            stream,
            until: accepted + head,
            request_until: accepted + request,
        }
    }
}

impl<S: Read + ReadTimeout> Read for Deadline<'_, S> {
    fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
        let left = self.until.saturating_duration_since(Instant::now());
        if left.is_zero() {
            return Err(io::ErrorKind::TimedOut.into());
        }
        // Sub-millisecond remainders are rounded up so the timeout is never zero.
        self.stream
            .set_read_timeout(Some(left.max(Duration::from_millis(1))))?;
        self.stream.read(buffer)
    }
}

impl<S: Read + ReadTimeout> Phases for Deadline<'_, S> {
    fn head_complete(&mut self) {
        self.until = self.request_until;
    }
}

/// Releases a connection slot when its connection ends.
struct Slot<'a>(&'a AtomicUsize);

impl Drop for Slot<'_> {
    fn drop(&mut self) {
        self.0.fetch_sub(1, Ordering::SeqCst);
    }
}

/// Why a request produced no verdict. The names are the whole error vocabulary.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Failure {
    BadRequest,
    Unauthorized,
    NotFound,
    MethodNotAllowed,
    TooLarge,
    ProhibitedLevel,
    LevelAboveConfiguration,
    Internal,
}

impl Failure {
    fn status(self) -> (u16, &'static str) {
        match self {
            Self::BadRequest | Self::ProhibitedLevel | Self::LevelAboveConfiguration => {
                (400, "Bad Request")
            }
            Self::Unauthorized => (401, "Unauthorized"),
            Self::NotFound => (404, "Not Found"),
            Self::MethodNotAllowed => (405, "Method Not Allowed"),
            Self::TooLarge => (413, "Content Too Large"),
            Self::Internal => (500, "Internal Server Error"),
        }
    }

    fn name(self) -> &'static str {
        match self {
            Self::BadRequest => "bad_request",
            Self::Unauthorized => "unauthorized",
            Self::NotFound => "not_found",
            Self::MethodNotAllowed => "method_not_allowed",
            Self::TooLarge => "too_large",
            Self::ProhibitedLevel => "prohibited_level",
            Self::LevelAboveConfiguration => "level_above_configuration",
            Self::Internal => "internal",
        }
    }
}

pub struct Daemon {
    pub config: Config,
    pub engine: Engine,
    pub key: SigningKey,
}

struct Request {
    method: String,
    path: String,
    authorization: Option<Vec<u8>>,
    content_type: Option<String>,
    body: Vec<u8>,
}

fn read_request(stream: &mut impl Phases, max_body: usize) -> Result<Request, Failure> {
    let mut reader = BufReader::new(stream);
    let mut head = Vec::new();
    loop {
        let before = head.len();
        reader
            .by_ref()
            .take((MAX_HEAD_BYTES - head.len()) as u64)
            .read_until(b'\n', &mut head)
            .map_err(|_| Failure::BadRequest)?;
        if head.len() == before || head.len() >= MAX_HEAD_BYTES {
            return Err(Failure::BadRequest);
        }
        if head.ends_with(b"\r\n\r\n") {
            break;
        }
    }
    reader.get_mut().head_complete();
    let head = std::str::from_utf8(&head[..head.len() - 4]).map_err(|_| Failure::BadRequest)?;
    let mut lines = head.split("\r\n");
    let mut request_line = lines.next().unwrap_or_default().split(' ');
    let (Some(method), Some(path), Some("HTTP/1.1"), None) = (
        request_line.next(),
        request_line.next(),
        request_line.next(),
        request_line.next(),
    ) else {
        return Err(Failure::BadRequest);
    };
    let mut request = Request {
        method: method.to_owned(),
        path: path.to_owned(),
        authorization: None,
        content_type: None,
        body: Vec::new(),
    };
    let mut length = None;
    let mut host = false;
    for line in lines {
        let (name, value) = line.split_once(':').ok_or(Failure::BadRequest)?;
        if name.is_empty() || name.contains(|c: char| c.is_whitespace()) {
            return Err(Failure::BadRequest);
        }
        let value = value.trim_matches([' ', '\t']);
        let repeated = match name.to_ascii_lowercase().as_str() {
            "content-length" => {
                let parsed = value
                    .bytes()
                    .all(|b| b.is_ascii_digit())
                    .then(|| value.parse::<usize>().ok())
                    .flatten()
                    .ok_or(Failure::BadRequest)?;
                length.replace(parsed).is_some()
            }
            "transfer-encoding" => return Err(Failure::BadRequest),
            "authorization" => request
                .authorization
                .replace(value.as_bytes().to_vec())
                .is_some(),
            "content-type" => request.content_type.replace(value.to_owned()).is_some(),
            "host" => std::mem::replace(&mut host, true),
            _ => false,
        };
        if repeated {
            return Err(Failure::BadRequest);
        }
    }
    if !host {
        return Err(Failure::BadRequest);
    }
    let length = length.unwrap_or(0);
    if length > max_body {
        // Read and discard a bounded body so the client sees the answer instead of a reset.
        let _ = io::copy(
            &mut reader.by_ref().take(length.min(MAX_DISCARD_BYTES) as u64),
            &mut io::sink(),
        );
        return Err(Failure::TooLarge);
    }
    request.body = vec![0; length];
    reader
        .read_exact(&mut request.body)
        .map_err(|_| Failure::BadRequest)?;
    Ok(request)
}

/// Write the whole response in one call, so it is not split into many small segments.
fn respond(stream: &mut impl Write, status: (u16, &str), body: &Value) -> io::Result<()> {
    let body = serde_json::to_vec(body).map_err(io::Error::other)?;
    let mut message = format!(
        "HTTP/1.1 {} {}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n",
        status.0,
        status.1,
        body.len()
    )
    .into_bytes();
    message.extend_from_slice(&body);
    stream.write_all(&message)?;
    stream.flush()
}

fn failure_body(failure: Failure) -> Value {
    json!({"api": API, "verdict": "error", "error": failure.name()})
}

/// The parsed body of `POST /v1/check`.
struct Check {
    run: String,
    attempt: String,
    /// The attempt's time on the episode clock, in whole seconds since the Unix epoch, as the
    /// trusted runner recorded it. The receipt is issued at this time; the host clock is never
    /// read, so a receipt cannot carry a time outside the episode the runner recorded.
    episode_at: u64,
    /// The same instant as a timestamp: clinical timeliness is assessed at it.
    assessed_at: jiff::Timestamp,
    checks: Vec<Domain>,
    level: Level,
    bindings: Bindings,
    candidate: Map<String, Value>,
}

const REQUEST_FIELDS: [&str; 8] = [
    "api",
    "attempt",
    "bindings",
    "candidate",
    "checks",
    "diagnostic_level",
    "episode_at",
    "run",
];

/// A SHA-256 digest as 64 lowercase hexadecimal characters.
fn parse_digest(value: &Value) -> Result<[u8; 32], Failure> {
    let text = value
        .as_str()
        .filter(|text| {
            text.len() == 64
                && text
                    .bytes()
                    .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
        })
        .ok_or(Failure::BadRequest)?;
    let mut bytes = [0; 32];
    hex::decode_to_slice(text, &mut bytes).map_err(|_| Failure::BadRequest)?;
    Ok(bytes)
}

/// One observed claim: `{"claim": token, "lines": [sha256 hex, ...]}` and nothing else.
fn parse_claim_binding(value: &Value) -> Result<ClaimBinding, Failure> {
    let object = value.as_object().ok_or(Failure::BadRequest)?;
    if object.len() != 2 {
        return Err(Failure::BadRequest);
    }
    let claim = object
        .get("claim")
        .and_then(Value::as_str)
        .filter(|claim| valid_token(claim))
        .ok_or(Failure::BadRequest)?
        .to_owned();
    let lines = object
        .get("lines")
        .and_then(Value::as_array)
        .ok_or(Failure::BadRequest)?
        .iter()
        .map(parse_digest)
        .collect::<Result<Vec<_>, _>>()?;
    Ok(ClaimBinding { claim, lines })
}

/// The runner's bindings:
///
/// - `ncci_claims`: `[{"claim": token, "lines": [digest, ...]}, ...]`, present exactly when NCCI
///   is selected. The pre-release form that named claims without their lines is refused.
/// - `pas_request`: the digest of the observed PAS request, present exactly when `pas` or
///   `cms_timeline` is selected.
fn parse_bindings(value: Option<&Value>, checks: &[Domain]) -> Result<Bindings, Failure> {
    let mut bindings = Bindings::default();
    if let Some(value) = value {
        let object = value.as_object().ok_or(Failure::BadRequest)?;
        for (key, value) in object {
            match key.as_str() {
                "ncci_claims" => {
                    let claims = value
                        .as_array()
                        .filter(|claims| !claims.is_empty())
                        .ok_or(Failure::BadRequest)?
                        .iter()
                        .map(parse_claim_binding)
                        .collect::<Result<Vec<_>, _>>()?;
                    let mut names: Vec<&str> =
                        claims.iter().map(|claim| claim.claim.as_str()).collect();
                    names.sort_unstable();
                    names.dedup();
                    if names.len() != claims.len() {
                        return Err(Failure::BadRequest);
                    }
                    bindings.ncci_claims = Some(claims);
                }
                "pas_request" => bindings.pas_request = Some(parse_digest(value)?),
                _ => return Err(Failure::BadRequest),
            }
        }
    }
    let pas_selected = checks.contains(&Domain::Pas) || checks.contains(&Domain::CmsTimeline);
    if checks.contains(&Domain::Ncci) != bindings.ncci_claims.is_some()
        || pas_selected != bindings.pas_request.is_some()
    {
        return Err(Failure::BadRequest);
    }
    Ok(bindings)
}

fn parse_check(body: &[u8], configured: Level) -> Result<Check, Failure> {
    let text = std::str::from_utf8(body).map_err(|_| Failure::BadRequest)?;
    let value = parse_json(text).map_err(|_| Failure::BadRequest)?;
    let object = value.as_object().ok_or(Failure::BadRequest)?;
    // Only these fields cross the boundary: task, chart and gold identifiers never do.
    if object
        .keys()
        .any(|key| !REQUEST_FIELDS.contains(&key.as_str()))
    {
        return Err(Failure::BadRequest);
    }
    if object.get("api").and_then(Value::as_str) != Some(API) {
        return Err(Failure::BadRequest);
    }
    let token = |name: &str| {
        object
            .get(name)
            .and_then(Value::as_str)
            .filter(|value| valid_token(value))
            .map(str::to_owned)
            .ok_or(Failure::BadRequest)
    };
    let (run, attempt) = (token("run")?, token("attempt")?);
    // Required: a non-negative whole second that the assessment clock can represent (through
    // the year 9999), which is also below 2^53, so it survives JCS unchanged.
    let episode_at = object
        .get("episode_at")
        .and_then(Value::as_u64)
        .filter(|seconds| *seconds <= MAX_SAFE_INTEGER)
        .ok_or(Failure::BadRequest)?;
    let assessed_at = i64::try_from(episode_at)
        .ok()
        .and_then(|seconds| jiff::Timestamp::from_second(seconds).ok())
        .ok_or(Failure::BadRequest)?;
    let mut checks = Vec::new();
    for check in object
        .get("checks")
        .and_then(Value::as_array)
        .filter(|checks| !checks.is_empty())
        .ok_or(Failure::BadRequest)?
    {
        let domain = check
            .as_str()
            .and_then(Domain::parse)
            .ok_or(Failure::BadRequest)?;
        if checks.contains(&domain) {
            return Err(Failure::BadRequest);
        }
        checks.push(domain);
    }
    checks.sort_unstable();
    let level = match object.get("diagnostic_level") {
        None => configured,
        Some(value) => {
            let level =
                Level::parse(value.as_str().ok_or(Failure::BadRequest)?).map_err(|error| {
                    match error {
                        LevelError::Prohibited => Failure::ProhibitedLevel,
                        LevelError::Unknown => Failure::BadRequest,
                    }
                })?;
            if level > configured {
                return Err(Failure::LevelAboveConfiguration);
            }
            level
        }
    };
    let bindings = parse_bindings(object.get("bindings"), &checks)?;
    let candidate = object
        .get("candidate")
        .and_then(Value::as_object)
        .ok_or(Failure::BadRequest)?
        .clone();
    if candidate.keys().any(|key| Domain::parse(key).is_none()) {
        return Err(Failure::BadRequest);
    }
    Ok(Check {
        run,
        attempt,
        episode_at,
        assessed_at,
        checks,
        level,
        bindings,
        candidate,
    })
}

impl Daemon {
    fn check(&self, body: &[u8]) -> Result<Value, Failure> {
        let started = Instant::now();
        let check = parse_check(body, self.config.level)?;
        let (violations, evaluated) =
            std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                let mut violations: Vec<Violation> = Vec::new();
                let mut evaluated = BTreeMap::new();
                for &domain in &check.checks {
                    let mut result = self.engine.check(
                        domain,
                        check.candidate.get(domain.as_str()),
                        &check.bindings,
                        check.assessed_at,
                    );
                    // A domain that evaluated nothing has nothing to attest: it fails.
                    if result.evaluated == 0 && result.violations.is_empty() {
                        result.violations.push(Violation::new(
                            domain,
                            diagnostics::Code::DomainMissing,
                            diagnostics::Locator::Document,
                        ));
                    }
                    violations.extend(result.violations);
                    evaluated.insert(domain.as_str().to_owned(), result.evaluated);
                }
                (violations, evaluated)
            }))
            .map_err(|_| Failure::Internal)?;
        let outcome = if violations.is_empty() {
            EvalOutcome::Pass
        } else {
            EvalOutcome::Fail
        };
        let mut finding_codes: Vec<String> = violations
            .iter()
            .map(|violation| violation.code.as_str().to_owned())
            .collect();
        finding_codes.sort_unstable();
        finding_codes.dedup();
        let checks: Vec<String> = check
            .checks
            .iter()
            .map(|domain| domain.as_str().to_owned())
            .collect();

        let mut random = zeroize::Zeroizing::new([0; 32]);
        getrandom::fill(random.as_mut()).map_err(|_| Failure::Internal)?;
        let nonce = SecretNonce::from_bytes(*random);
        let verdict = Value::Array(violations.iter().map(|v| v.audit()).collect());
        let payload = EvalPayload {
            schema_version: EVAL_SCHEMA_VERSION,
            engine_version: env!("CARGO_PKG_VERSION").to_owned(),
            engine_build: env!("MEDVERIFY_ENGINE_BUILD").to_owned(),
            index_digest: self.engine.index_digest,
            policy_digest: self.engine.policy_digest,
            run: check.run.clone(),
            attempt: check.attempt.clone(),
            quarter: self.engine.quarter.clone(),
            checks,
            evaluated,
            diagnostic_level: check.level.as_str().to_owned(),
            outcome,
            finding_codes,
            // The exact request bytes, so no two different requests share a commitment.
            input_commitment: eval_commitment_bytes(&nonce, b"MedVerify eval input v2\0", body),
            verdict_commitment: eval_commitment(&nonce, b"MedVerify eval verdict v2\0", &verdict)
                .map_err(|_| Failure::Internal)?,
            // The episode clock, from the trusted runner; never the host clock.
            issued_at: check.episode_at,
            elapsed_us: u64::try_from(started.elapsed().as_micros()).unwrap_or(u64::MAX),
        };
        // The signer refuses a pass without work in every selected domain.
        let receipt = sign_eval(&payload, &self.key).map_err(|_| Failure::Internal)?;
        let receipt_id = hex::encode(Sha256::digest(&receipt));
        let body_text = std::str::from_utf8(body).map_err(|_| Failure::Internal)?;
        // The full receipt and the commitment openings go to trusted storage only.
        let opening = json!({
            "receipt_sha256": receipt_id,
            "nonce": hex::encode(nonce.as_bytes()),
            "request_body": body_text,
            "verdict": verdict,
        });
        let opening = serde_json::to_vec(&opening).map_err(|_| Failure::Internal)?;
        // The receipt and its opening become visible together, or not at all. Nothing is
        // answered until they are.
        crate::audit::publish(&self.config.audit_dir, &receipt_id, &receipt, &opening)
            .map_err(|_| Failure::Internal)?;

        let mut response = Map::new();
        response.insert("api".into(), API.into());
        response.insert(
            "agent_view".into(),
            diagnostics::agent_view(check.level, outcome == EvalOutcome::Pass, &violations),
        );
        response.insert("level".into(), check.level.as_str().into());
        response.insert("receipt_sha256".into(), receipt_id.into());
        Ok(Value::Object(response))
    }

    fn handle(&self, request: Result<Request, Failure>) -> ((u16, &'static str), Value) {
        let request = match request {
            Ok(request) => request,
            Err(failure) => return (failure.status(), failure_body(failure)),
        };
        let result = match (request.method.as_str(), request.path.as_str()) {
            ("GET", "/v1/health") => Ok(json!({"api": API, "status": "ok"})),
            ("POST", "/v1/check") => {
                let token = request
                    .authorization
                    .as_deref()
                    .and_then(|value| value.strip_prefix(b"Bearer "));
                if !token.is_some_and(|token| self.config.token_matches(token)) {
                    Err(Failure::Unauthorized)
                } else if request
                    .content_type
                    .as_deref()
                    .is_none_or(|kind| !kind.eq_ignore_ascii_case("application/json"))
                {
                    Err(Failure::BadRequest)
                } else {
                    self.check(&request.body)
                }
            }
            (_, "/v1/health" | "/v1/check") => Err(Failure::MethodNotAllowed),
            _ => Err(Failure::NotFound),
        };
        match result {
            Ok(body) => ((200, "OK"), body),
            Err(failure) => (failure.status(), failure_body(failure)),
        }
    }

    fn serve_stream<S: Read + Write + ReadTimeout>(&self, mut stream: S, accepted: Instant) {
        let request = read_request(
            &mut Deadline::new(&mut stream, accepted, HEAD_DEADLINE, REQUEST_DEADLINE),
            self.config.max_request_bytes,
        );
        let (status, body) = self.handle(request);
        let _ = respond(&mut stream, status, &body);
    }

    /// Serve each accepted connection on its own thread, up to [`MAX_CONNECTIONS`] at once.
    fn serve<S, I>(&self, incoming: I, set_write_timeout: impl Fn(&S) -> io::Result<()>)
    where
        S: Read + Write + ReadTimeout + Send,
        I: Iterator<Item = io::Result<S>>,
    {
        let active = AtomicUsize::new(0);
        std::thread::scope(|scope| {
            for stream in incoming {
                let Ok(stream) = stream else { continue };
                let accepted = Instant::now();
                if active.fetch_add(1, Ordering::SeqCst) >= MAX_CONNECTIONS {
                    // Over the limit: close the connection unanswered.
                    active.fetch_sub(1, Ordering::SeqCst);
                    continue;
                }
                if set_write_timeout(&stream).is_err() {
                    active.fetch_sub(1, Ordering::SeqCst);
                    continue;
                }
                let active = &active;
                let spawned = std::thread::Builder::new().spawn_scoped(scope, move || {
                    let _slot = Slot(active);
                    self.serve_stream(stream, accepted);
                });
                // A thread that could not start never took the slot's guard.
                if spawned.is_err() {
                    active.fetch_sub(1, Ordering::SeqCst);
                }
            }
        });
    }

    /// Bind, announce the address on standard output, then serve until the process ends.
    pub fn run(&self) -> io::Result<()> {
        crate::audit::prepare_root(&self.config.audit_dir)?;
        match &self.config.listen {
            Listen::Tcp(address) => {
                let listener = std::net::TcpListener::bind(address)?;
                println!(
                    "medverify-daemon listening on tcp:{}",
                    listener.local_addr()?
                );
                io::stdout().flush()?;
                self.serve(listener.incoming(), |stream: &std::net::TcpStream| {
                    stream.set_write_timeout(Some(WRITE_TIMEOUT))
                });
            }
            #[cfg(unix)]
            Listen::Unix(path) => {
                use std::os::unix::fs::PermissionsExt;
                remove_stale_socket(path)?;
                let listener = std::os::unix::net::UnixListener::bind(path)?;
                fs::set_permissions(path, fs::Permissions::from_mode(0o600))?;
                println!("medverify-daemon listening on unix:{}", path.display());
                io::stdout().flush()?;
                self.serve(
                    listener.incoming(),
                    |stream: &std::os::unix::net::UnixStream| {
                        stream.set_write_timeout(Some(WRITE_TIMEOUT))
                    },
                );
            }
        }
        Ok(())
    }
}

/// A socket left by an earlier daemon is removed so the same volume can be reused after a
/// restart. A path that is not a socket, or a socket another process still answers on, is
/// left alone and the start fails.
#[cfg(unix)]
fn remove_stale_socket(path: &Path) -> io::Result<()> {
    use std::os::unix::fs::FileTypeExt;
    let metadata = match fs::symlink_metadata(path) {
        Ok(metadata) => metadata,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(()),
        Err(error) => return Err(error),
    };
    if !metadata.file_type().is_socket() {
        return Err(io::Error::new(
            io::ErrorKind::AlreadyExists,
            "the socket path exists and is not a socket",
        ));
    }
    match std::os::unix::net::UnixStream::connect(path) {
        Ok(_) => Err(io::Error::new(
            io::ErrorKind::AddrInUse,
            "another process is serving on the socket",
        )),
        Err(error) if error.kind() == io::ErrorKind::ConnectionRefused => fs::remove_file(path),
        Err(error) => Err(error),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parse(text: &str) -> Result<Request, Failure> {
        read_request(&mut text.as_bytes(), 64)
    }

    #[test]
    fn http_reader_rejects_ambiguous_framing() {
        let ok =
            parse("POST /v1/check HTTP/1.1\r\nHost: x\r\nContent-Length: 2\r\n\r\n{}").unwrap();
        assert_eq!(
            (ok.method.as_str(), ok.body.as_slice()),
            ("POST", &b"{}"[..])
        );
        for bad in [
            "POST /v1/check HTTP/1.0\r\nHost: x\r\n\r\n",
            "POST /v1/check HTTP/1.1\r\nContent-Length: 0\r\n\r\n",
            "POST /v1/check HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n",
            "POST /v1/check HTTP/1.1\r\nHost: x\r\nContent-Length: 1\r\nContent-Length: 1\r\n\r\n{",
            "POST /v1/check HTTP/1.1\r\nHost: x\r\nContent-Length: +1\r\n\r\n{",
            "POST /v1/check HTTP/1.1\r\nHost: x\r\n Folded: y\r\n\r\n",
            "POST /v1/check HTTP/1.1\r\nHost: x\r\nContent-Length: 5\r\n\r\n{}",
        ] {
            assert!(parse(bad).is_err(), "{bad:?}");
        }
        assert_eq!(
            parse("POST /v1/check HTTP/1.1\r\nHost: x\r\nContent-Length: 65\r\n\r\n").err(),
            Some(Failure::TooLarge)
        );
    }

    /// Delivers `bytes` one at a time, each after `pause`, like a client trickling a request.
    struct Trickle {
        bytes: Vec<u8>,
        at: usize,
        pause: Duration,
    }

    impl Read for Trickle {
        fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
            if self.at == self.bytes.len() || buffer.is_empty() {
                return Ok(0);
            }
            std::thread::sleep(self.pause);
            buffer[0] = self.bytes[self.at];
            self.at += 1;
            Ok(1)
        }
    }

    impl ReadTimeout for Trickle {
        fn set_read_timeout(&self, _: Option<Duration>) -> io::Result<()> {
            Ok(())
        }
    }

    #[test]
    fn deadlines_bound_the_whole_head_and_request_not_each_read() {
        // Regression: a 30 s timeout per read let a client that sent one byte every few
        // seconds hold the connection indefinitely.
        let head = b"POST /v1/check HTTP/1.1\r\nHost: x\r\nContent-Length: 4\r\n\r\n".to_vec();
        let read = |bytes: Vec<u8>, head_deadline: u64, request_deadline: u64| {
            let mut stream = Trickle {
                bytes,
                at: 0,
                pause: Duration::from_millis(2),
            };
            read_request(
                &mut Deadline::new(
                    &mut stream,
                    Instant::now(),
                    Duration::from_millis(head_deadline),
                    Duration::from_millis(request_deadline),
                ),
                64,
            )
        };
        let mut whole = head.clone();
        whole.extend_from_slice(b"{\"a\"}"[..4].as_ref());
        // Each byte arrives long before any per-read timeout, but the head takes longer than
        // its deadline.
        assert_eq!(
            read(whole.clone(), 20, 10_000).err(),
            Some(Failure::BadRequest)
        );
        // The head arrives in time but the body does not.
        let body_deadline = (head.len() as u64) * 2 + 2;
        assert_eq!(
            read(whole.clone(), 10_000, body_deadline).err(),
            Some(Failure::BadRequest)
        );
        // Control: the same request within both deadlines is read.
        let request = read(whole, 10_000, 10_000).unwrap();
        assert_eq!(request.body, b"{\"a\"");
    }

    #[test]
    fn check_requests_accept_only_runner_fields_and_bounded_levels() {
        let digest = "ab".repeat(32);
        let claim = |name: &str| json!({"claim": name, "lines": [digest.clone(), digest.clone()]});
        let base = json!({"api": API, "run": "r1", "attempt": "a1", "episode_at": 1_793_638_800u64,
            "checks": ["ncci"], "bindings": {"ncci_claims": [claim("c1")]}, "candidate": {}});
        let parse = |value: &Value| parse_check(value.to_string().as_bytes(), Level::L2);
        let parsed = parse(&base).unwrap();
        // Repeated digests are separate occurrences of identical lines.
        assert_eq!(
            parsed.bindings.ncci_claims,
            Some(vec![ClaimBinding {
                claim: "c1".into(),
                lines: vec![[0xab; 32]; 2]
            }])
        );
        let mut empty = base.clone();
        empty["bindings"]["ncci_claims"][0]["lines"] = json!([]);
        assert!(parse(&empty).is_ok());
        // NCCI membership comes from the runner: required, distinct claims, well-formed digests.
        for bindings in [
            json!(null),
            json!({}),
            json!({"ncci_claims": []}),
            // The pre-release names-only form.
            json!({"ncci_claims": ["c1"]}),
            json!({"ncci_claims": [claim("c1"), claim("c1")]}),
            json!({"ncci_claims": [claim("has space")]}),
            json!({"ncci_claims": [{"claim": "c1"}]}),
            json!({"ncci_claims": [{"claim": "c1", "lines": digest.clone()}]}),
            json!({"ncci_claims": [{"claim": "c1", "lines": ["AB".repeat(32)]}]}),
            json!({"ncci_claims": [{"claim": "c1", "lines": ["ab".repeat(31)]}]}),
            json!({"ncci_claims": [{"claim": "c1", "lines": [1]}]}),
            json!({"ncci_claims": [{"claim": "c1", "lines": [], "id": 1}]}),
            json!({"ncci_claims": [claim("c1")], "task_id": "t"}),
        ] {
            let mut bound = base.clone();
            bound["bindings"] = bindings.clone();
            assert_eq!(parse(&bound).err(), Some(Failure::BadRequest), "{bindings}");
        }
        let mut unbound = base.clone();
        unbound.as_object_mut().unwrap().remove("bindings");
        assert_eq!(parse(&unbound).err(), Some(Failure::BadRequest));
        let mut unneeded = base.clone();
        unneeded["checks"] = json!(["pas"]);
        assert_eq!(parse(&unneeded).err(), Some(Failure::BadRequest));
        // The observed PAS request binds `pas` and `cms_timeline`, and only them.
        let pas = json!({"api": API, "run": "r1", "attempt": "a1", "episode_at": 1_793_638_800u64,
            "checks": ["pas"], "bindings": {"pas_request": digest.clone()}, "candidate": {}});
        assert_eq!(parse(&pas).unwrap().bindings.pas_request, Some([0xab; 32]));
        for checks in [json!(["cms_timeline"]), json!(["pas", "cms_timeline"])] {
            let mut selected = pas.clone();
            selected["checks"] = checks.clone();
            assert!(parse(&selected).is_ok(), "{checks}");
        }
        let mut both = base.clone();
        both["checks"] = json!(["ncci", "cms_timeline"]);
        both["bindings"]["pas_request"] = json!(digest.clone());
        assert!(parse(&both).is_ok());
        for bindings in [
            json!(null),
            json!({}),
            json!({"pas_request": null}),
            json!({"pas_request": "AB".repeat(32)}),
            json!({"pas_request": "ab".repeat(31)}),
            json!({"pas_request": ["ab".repeat(32)]}),
            json!({"pas_request": digest.clone(), "ncci_claims": [claim("c1")]}),
        ] {
            let mut bound = pas.clone();
            bound["bindings"] = bindings.clone();
            assert_eq!(parse(&bound).err(), Some(Failure::BadRequest), "{bindings}");
        }
        let mut unbound = pas.clone();
        unbound.as_object_mut().unwrap().remove("bindings");
        for checks in [json!(["pas"]), json!(["cms_timeline"])] {
            unbound["checks"] = checks.clone();
            assert_eq!(parse(&unbound).err(), Some(Failure::BadRequest), "{checks}");
        }
        let mut extra = base.clone();
        extra["bindings"]["pas_request"] = json!(digest.clone());
        assert_eq!(parse(&extra).err(), Some(Failure::BadRequest));
        for (field, value) in [
            ("task_id", json!("task-1")),
            ("chart", json!({})),
            ("gold", json!([])),
        ] {
            let mut extra = base.clone();
            extra[field] = value;
            assert_eq!(parse(&extra).err(), Some(Failure::BadRequest), "{field}");
        }
        let mut level = base.clone();
        level["diagnostic_level"] = json!("L4");
        assert_eq!(parse(&level).err(), Some(Failure::ProhibitedLevel));
        level["diagnostic_level"] = json!("L3");
        assert_eq!(parse(&level).err(), Some(Failure::LevelAboveConfiguration));
        level["diagnostic_level"] = json!("L0");
        assert_eq!(parse(&level).unwrap().level, Level::L0);
        let mut wrong = base.clone();
        wrong["candidate"] = json!({"gold": {}});
        assert_eq!(parse(&wrong).err(), Some(Failure::BadRequest));
        wrong = base.clone();
        wrong["checks"] = json!(["ncci", "ncci"]);
        assert_eq!(parse(&wrong).err(), Some(Failure::BadRequest));
        wrong = base.clone();
        wrong["run"] = json!("has space");
        assert_eq!(parse(&wrong).err(), Some(Failure::BadRequest));
    }

    #[test]
    fn check_requests_require_the_runners_episode_time() {
        // Regression: receipts were stamped with the host clock, so a receipt could carry a
        // time outside the episode the runner recorded.
        let digest = "ab".repeat(32);
        let base = json!({"api": API, "run": "r1", "attempt": "a1", "episode_at": 1_793_638_800u64,
            "checks": ["pas"], "bindings": {"pas_request": digest}, "candidate": {}});
        let parse = |value: &Value| parse_check(value.to_string().as_bytes(), Level::L2);
        let last = u64::try_from(jiff::Timestamp::MAX.as_second()).unwrap();
        assert!(last < MAX_SAFE_INTEGER);
        assert_eq!(parse(&base).unwrap().episode_at, 1_793_638_800);
        let mut missing = base.clone();
        missing.as_object_mut().unwrap().remove("episode_at");
        assert_eq!(parse(&missing).err(), Some(Failure::BadRequest));
        for value in [
            json!(-1),
            json!(1.5),
            json!("1793638800"),
            json!(null),
            json!(MAX_SAFE_INTEGER + 1),
            // Audit 2, P1-4: the episode time is also the assessment instant, so it must be a
            // time the clock can represent.
            json!(MAX_SAFE_INTEGER),
            json!(last + 1),
        ] {
            let mut bad = base.clone();
            bad["episode_at"] = value.clone();
            assert_eq!(parse(&bad).err(), Some(Failure::BadRequest), "{value}");
        }
        let mut edge = base.clone();
        edge["episode_at"] = json!(last);
        let parsed = parse(&edge).unwrap();
        assert_eq!(parsed.episode_at, last);
        assert_eq!(
            parsed.assessed_at.as_second(),
            jiff::Timestamp::MAX.as_second()
        );
        assert_eq!(parse(&base).unwrap().assessed_at.as_second(), 1_793_638_800);
        assert_eq!(
            parse_check(br#"{"api":"medverify.check/v1","api":"x"}"#, Level::L2).err(),
            Some(Failure::BadRequest)
        );
    }
}
