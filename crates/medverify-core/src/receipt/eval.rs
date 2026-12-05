//! Version 2 evaluation receipts: a COSE_Sign1 envelope (RFC 9052, CBOR tag 18) over the
//! attached RFC 8785 canonical JSON of the payload, signed with Ed25519 under the fully
//! specified algorithm identifier -19 (RFC 9864).

use super::{valid_engine_version, CommitmentWriter, Hex, ReceiptError, SecretNonce};
use crate::fhir_pas::{parse_json, REVIEWER_POLICY_TOML, SERVICE_KINDS_TOML};
use crate::icd10::Icd10Set;
use crate::index::{MmapMueIndex, MmapPtpIndex};
use crate::wiser::WASHINGTON_POLICY_TOML;
use ed25519_dalek::{Signature, Signer, SigningKey, VerifyingKey};
use hmac::{Hmac, KeyInit, Mac};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;

pub const MAX_EVAL_RECEIPT_BYTES: usize = 16 * 1024;
pub const EVAL_SCHEMA_VERSION: u8 = 2;
/// COSE algorithm identifier for Ed25519 (RFC 9864).
pub const ALG_ED25519: i64 = -19;
/// The polymorphic EdDSA identifier, which does not fix the curve. Rejected.
pub const ALG_EDDSA: i64 = -8;
const COSE_SIGN1_TAG: u64 = 18;
const HEADER_ALG: i64 = 1;
const HEADER_KID: i64 = 4;
const MAX_TOKEN: usize = 64;
const MAX_FINDINGS: usize = 64;
/// Domains a trusted runner can select, in schema order.
pub const DOMAINS: [&str; 5] = ["cms_timeline", "ncci", "pas", "state_reviewer", "wiser"];
pub const LEVELS: [&str; 4] = ["L0", "L1", "L2", "L3"];
/// The largest integer every JSON reader holds exactly (RFC 8785 section 3.2.2.3, I-JSON).
pub const MAX_SAFE_INTEGER: u64 = (1 << 53) - 1;
const SOURCE_MARKER: &str = " src-sha256:";

#[derive(Clone, Copy, Debug, Eq, PartialEq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum EvalOutcome {
    Pass,
    Fail,
    Error,
}

/// The signed statement. Private input, findings detail and the nonce stay in trusted storage.
#[derive(Clone, Debug, Eq, PartialEq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct EvalPayload {
    pub schema_version: u8,
    pub engine_version: String,
    pub engine_build: String,
    #[serde(with = "hex32")]
    pub index_digest: [u8; 32],
    #[serde(with = "hex32")]
    pub policy_digest: [u8; 32],
    pub run: String,
    pub attempt: String,
    /// The catalog quarter whose pinned indexes were loaded, such as `2026q4`.
    pub quarter: String,
    pub checks: Vec<String>,
    /// Records each selected domain evaluated. A pass needs at least one in every domain.
    pub evaluated: BTreeMap<String, u64>,
    pub diagnostic_level: String,
    pub outcome: EvalOutcome,
    pub finding_codes: Vec<String>,
    #[serde(with = "hex32")]
    pub input_commitment: [u8; 32],
    #[serde(with = "hex32")]
    pub verdict_commitment: [u8; 32],
    /// Issue time on the episode clock, in whole seconds since the Unix epoch, as supplied by
    /// the trusted runner for this attempt. The daemon never reads the host clock for it.
    pub issued_at: u64,
    /// Evaluation time in microseconds.
    pub elapsed_us: u64,
}

mod hex32 {
    use super::Hex;
    use serde::{Deserialize, Deserializer, Serialize, Serializer};

    pub fn serialize<S: Serializer>(value: &[u8; 32], serializer: S) -> Result<S::Ok, S::Error> {
        Hex(*value).serialize(serializer)
    }

    pub fn deserialize<'de, D: Deserializer<'de>>(deserializer: D) -> Result<[u8; 32], D::Error> {
        Hex::<32>::deserialize(deserializer).map(|hex| hex.0)
    }
}

/// An opaque run or attempt token: 1 to 64 ASCII letters, digits, `.`, `_` or `-`.
pub fn valid_token(value: &str) -> bool {
    (1..=MAX_TOKEN).contains(&value.len())
        && value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'.' | b'_' | b'-'))
}

fn valid_finding_code(value: &str) -> bool {
    let bytes = value.as_bytes();
    (1..=48).contains(&bytes.len())
        && bytes[0].is_ascii_lowercase()
        && bytes
            .iter()
            .all(|&byte| byte.is_ascii_lowercase() || byte.is_ascii_digit() || byte == b'_')
}

fn sorted_unique(values: &[String]) -> bool {
    values.windows(2).all(|pair| pair[0] < pair[1])
}

/// `YYYYqN`, for example `2026q4`.
pub fn valid_quarter(value: &str) -> bool {
    let bytes = value.as_bytes();
    bytes.len() == 6
        && bytes[..4].iter().all(u8::is_ascii_digit)
        && bytes[4] == b'q'
        && (b'1'..=b'4').contains(&bytes[5])
}

/// The build string ends with the SHA-256 of the verifier's sources, so two different
/// verifier revisions never sign the same identity.
fn valid_build(value: &str) -> bool {
    (1..=160).contains(&value.len())
        && value.bytes().all(|byte| (b' '..=b'~').contains(&byte))
        && value.rsplit_once(SOURCE_MARKER).is_some_and(|(_, digest)| {
            digest.len() == 64
                && digest
                    .bytes()
                    .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
        })
}

/// Whether every number in `value` is one that RFC 8785 serializes without loss: an integer of
/// at most 2^53 - 1 in magnitude, or a finite binary64 value parsed as one.
pub fn lossless_numbers(value: &Value) -> bool {
    match value {
        Value::Number(number) => {
            if let Some(unsigned) = number.as_u64() {
                unsigned <= MAX_SAFE_INTEGER
            } else if let Some(signed) = number.as_i64() {
                signed.unsigned_abs() <= MAX_SAFE_INTEGER
            } else {
                number.as_f64().is_some_and(f64::is_finite)
            }
        }
        Value::Array(values) => values.iter().all(lossless_numbers),
        Value::Object(object) => object.values().all(lossless_numbers),
        _ => true,
    }
}

impl EvalPayload {
    fn valid(&self) -> bool {
        self.schema_version == EVAL_SCHEMA_VERSION
            && valid_engine_version(&self.engine_version)
            && valid_build(&self.engine_build)
            && valid_token(&self.run)
            && valid_token(&self.attempt)
            && valid_quarter(&self.quarter)
            && self.issued_at <= MAX_SAFE_INTEGER
            && self.elapsed_us <= MAX_SAFE_INTEGER
            && self.evaluated.keys().eq(self.checks.iter())
            && self
                .evaluated
                .values()
                .all(|count| *count <= MAX_SAFE_INTEGER)
            && !self.checks.is_empty()
            && sorted_unique(&self.checks)
            && self
                .checks
                .iter()
                .all(|check| DOMAINS.contains(&check.as_str()))
            && LEVELS.contains(&self.diagnostic_level.as_str())
            && self.finding_codes.len() <= MAX_FINDINGS
            && sorted_unique(&self.finding_codes)
            && self
                .finding_codes
                .iter()
                .all(|code| valid_finding_code(code))
            && match self.outcome {
                // A pass attests that every selected domain evaluated something.
                EvalOutcome::Pass => {
                    self.finding_codes.is_empty() && self.evaluated.values().all(|count| *count > 0)
                }
                EvalOutcome::Fail => !self.finding_codes.is_empty(),
                EvalOutcome::Error => true,
            }
    }

    /// The exact attached payload bytes: RFC 8785 canonical JSON.
    pub fn canonical_bytes(&self) -> Result<Vec<u8>, ReceiptError> {
        serde_json_canonicalizer::to_vec(self).map_err(|_| ReceiptError::Encoding)
    }
}

/// HMAC-SHA-256 commitment to the RFC 8785 form of `value`, keyed by the receipt's nonce.
/// A value with a number RFC 8785 cannot carry exactly is refused, so two different values can
/// never share commitment bytes.
pub fn eval_commitment(
    nonce: &SecretNonce,
    domain: &[u8],
    value: &Value,
) -> Result<[u8; 32], ReceiptError> {
    if !lossless_numbers(value) {
        return Err(ReceiptError::Encoding);
    }
    let mut mac = CommitmentWriter(
        Hmac::new_from_slice(nonce.as_bytes()).expect("HMAC accepts keys of any length"),
    );
    mac.0.update(domain);
    serde_json_canonicalizer::to_writer(value, &mut mac).map_err(|_| ReceiptError::Encoding)?;
    Ok(mac.0.finalize().into_bytes().into())
}

/// Domain tag of [`ncci_line_digest`].
pub const NCCI_LINE_DOMAIN: &[u8] = b"MedVerify NCCI line v1\0";

/// SHA-256 over [`NCCI_LINE_DOMAIN`] and the RFC 8785 form of one NCCI claim line object,
/// including its modifier evidence. A trusted runner computes the same digest for each line it
/// observed, so the daemon can bind claim membership and line order to that observation. Only an
/// object whose numbers RFC 8785 carries exactly has a digest.
pub fn ncci_line_digest(line: &Value) -> Result<[u8; 32], ReceiptError> {
    if !line.is_object() || !lossless_numbers(line) {
        return Err(ReceiptError::Encoding);
    }
    let canonical = serde_json_canonicalizer::to_vec(line).map_err(|_| ReceiptError::Encoding)?;
    Ok(Sha256::new()
        .chain_update(NCCI_LINE_DOMAIN)
        .chain_update(canonical)
        .finalize()
        .into())
}

/// Domain tag of [`pas_request_digest`].
pub const PAS_REQUEST_DOMAIN: &[u8] = b"MedVerify PAS request v1\0";

/// SHA-256 over [`PAS_REQUEST_DOMAIN`] and the UTF-8 bytes of a PAS request document exactly as
/// it was submitted. A trusted runner computes it from the request it observed, so the daemon
/// can check that the `pas` and `cms_timeline` domains both evaluate that request. The text is
/// hashed as is: a re-serialized document has a different digest.
pub fn pas_request_digest(document: &str) -> [u8; 32] {
    Sha256::new()
        .chain_update(PAS_REQUEST_DOMAIN)
        .chain_update(document.as_bytes())
        .finalize()
        .into()
}

/// HMAC-SHA-256 commitment to exact bytes, such as a request body as received.
pub fn eval_commitment_bytes(nonce: &SecretNonce, domain: &[u8], bytes: &[u8]) -> [u8; 32] {
    let mut mac =
        <Hmac<Sha256> as KeyInit>::new_from_slice(nonce.as_bytes()).expect("HMAC accepts any key");
    mac.update(domain);
    mac.update(bytes);
    mac.finalize().into_bytes().into()
}

fn framed_digest(domain: &[u8], parts: &[&[u8]]) -> [u8; 32] {
    let mut hash = Sha256::new().chain_update(domain);
    for part in parts {
        hash = hash
            .chain_update((part.len() as u64).to_be_bytes())
            .chain_update(part);
    }
    hash.finalize().into()
}

/// SHA-256 over the loaded PTP, MUE and ICD-10-CM files, each preceded by its length.
pub fn eval_index_digest(ptp: &MmapPtpIndex, mue: &MmapMueIndex, icd10: &Icd10Set) -> [u8; 32] {
    framed_digest(
        b"MedVerify eval index bundle v2\0",
        &[ptp.file_bytes(), mue.file_bytes(), icd10.file_bytes()],
    )
}

/// SHA-256 over the bundled public WISeR, state reviewer and CMS service classification
/// tables.
pub fn eval_policy_digest() -> [u8; 32] {
    framed_digest(
        b"MedVerify eval policy bundle v2\0",
        &[
            WASHINGTON_POLICY_TOML.as_bytes(),
            REVIEWER_POLICY_TOML.as_bytes(),
            SERVICE_KINDS_TOML.as_bytes(),
        ],
    )
}

mod cbor {
    //! The deterministic CBOR subset COSE_Sign1 needs: unsigned and negative integers, byte and
    //! text strings, arrays, maps and tags, each in its shortest head. Indefinite lengths,
    //! floats, simple values and trailing bytes are rejected.

    pub fn head(out: &mut Vec<u8>, major: u8, value: u64) {
        let major = major << 5;
        match value {
            0..=23 => out.push(major | value as u8),
            24..=0xff => out.extend([major | 24, value as u8]),
            0x100..=0xffff => {
                out.push(major | 25);
                out.extend((value as u16).to_be_bytes());
            }
            0x1_0000..=0xffff_ffff => {
                out.push(major | 26);
                out.extend((value as u32).to_be_bytes());
            }
            _ => {
                out.push(major | 27);
                out.extend(value.to_be_bytes());
            }
        }
    }

    pub fn int(out: &mut Vec<u8>, value: i64) {
        if value >= 0 {
            head(out, 0, value as u64);
        } else {
            head(out, 1, !(value as u64));
        }
    }

    pub fn bytes(out: &mut Vec<u8>, value: &[u8]) {
        head(out, 2, value.len() as u64);
        out.extend_from_slice(value);
    }

    pub fn text(out: &mut Vec<u8>, value: &str) {
        head(out, 3, value.len() as u64);
        out.extend_from_slice(value.as_bytes());
    }

    #[derive(Debug, PartialEq)]
    pub enum Item<'a> {
        Int(i64),
        Bytes(&'a [u8]),
        Text(&'a str),
    }

    pub struct Reader<'a> {
        data: &'a [u8],
        at: usize,
    }

    impl<'a> Reader<'a> {
        pub fn new(data: &'a [u8]) -> Self {
            Self { data, at: 0 }
        }

        pub fn finished(&self) -> bool {
            self.at == self.data.len()
        }

        fn take(&mut self, n: usize) -> Option<&'a [u8]> {
            let end = self.at.checked_add(n)?;
            let slice = self.data.get(self.at..end)?;
            self.at = end;
            Some(slice)
        }

        /// Major type and argument of the next head, requiring the shortest encoding.
        pub fn head(&mut self) -> Option<(u8, u64)> {
            let first = *self.take(1)?.first()?;
            let (major, info) = (first >> 5, first & 0x1f);
            let value = match info {
                0..=23 => u64::from(info),
                24 => u64::from(self.take(1)?[0]),
                25 => u64::from(u16::from_be_bytes(self.take(2)?.try_into().ok()?)),
                26 => u64::from(u32::from_be_bytes(self.take(4)?.try_into().ok()?)),
                27 => u64::from_be_bytes(self.take(8)?.try_into().ok()?),
                _ => return None,
            };
            let minimal = match info {
                24 => value >= 24,
                25 => value > 0xff,
                26 => value > 0xffff,
                27 => value > 0xffff_ffff,
                _ => true,
            };
            minimal.then_some((major, value))
        }

        pub fn expect(&mut self, major: u8) -> Option<u64> {
            let (found, value) = self.head()?;
            (found == major).then_some(value)
        }

        pub fn bytes(&mut self) -> Option<&'a [u8]> {
            let len = usize::try_from(self.expect(2)?).ok()?;
            self.take(len)
        }

        pub fn item(&mut self) -> Option<Item<'a>> {
            match self.head()? {
                (0, value) => Some(Item::Int(i64::try_from(value).ok()?)),
                (1, value) => Some(Item::Int(-1 - i64::try_from(value).ok()?)),
                (2, len) => Some(Item::Bytes(self.take(usize::try_from(len).ok()?)?)),
                (3, len) => Some(Item::Text(
                    std::str::from_utf8(self.take(usize::try_from(len).ok()?)?).ok()?,
                )),
                _ => None,
            }
        }

        /// A map of integer labels to integer, byte or text values. A repeated label is
        /// rejected.
        pub fn header_map(&mut self) -> Option<Vec<(i64, Item<'a>)>> {
            let count = self.expect(5)?;
            let mut entries: Vec<(i64, Item<'a>)> = Vec::new();
            for _ in 0..count {
                let Item::Int(label) = self.item()? else {
                    return None;
                };
                if entries.iter().any(|(seen, _)| *seen == label) {
                    return None;
                }
                entries.push((label, self.item()?));
            }
            Some(entries)
        }
    }
}

fn protected_header() -> Vec<u8> {
    let mut out = Vec::new();
    cbor::head(&mut out, 5, 1);
    cbor::int(&mut out, HEADER_ALG);
    cbor::int(&mut out, ALG_ED25519);
    out
}

/// The COSE Sig_structure for COSE_Sign1 with empty external data.
fn sig_structure(protected: &[u8], payload: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(payload.len() + protected.len() + 24);
    cbor::head(&mut out, 4, 4);
    cbor::text(&mut out, "Signature1");
    cbor::bytes(&mut out, protected);
    cbor::bytes(&mut out, &[]);
    cbor::bytes(&mut out, payload);
    out
}

/// Sign a payload into a tagged COSE_Sign1 document with an empty unprotected header.
pub fn sign_eval(payload: &EvalPayload, key: &SigningKey) -> Result<Vec<u8>, ReceiptError> {
    if !payload.valid() {
        return Err(ReceiptError::InvalidReceipt);
    }
    let attached = payload.canonical_bytes()?;
    let protected = protected_header();
    let signature = key.sign(&sig_structure(&protected, &attached));
    let mut out = Vec::new();
    cbor::head(&mut out, 6, COSE_SIGN1_TAG);
    cbor::head(&mut out, 4, 4);
    cbor::bytes(&mut out, &protected);
    cbor::head(&mut out, 5, 0);
    cbor::bytes(&mut out, &attached);
    cbor::bytes(&mut out, &signature.to_bytes());
    if out.len() > MAX_EVAL_RECEIPT_BYTES {
        return Err(ReceiptError::Encoding);
    }
    Ok(out)
}

fn parse_key(public_key: &[u8]) -> Result<VerifyingKey, ReceiptError> {
    if public_key.len() > super::MAX_PUBLIC_KEY_BYTES {
        return Err(ReceiptError::InvalidPublicKey);
    }
    let key = public_key
        .strip_suffix(b"\r\n")
        .or_else(|| public_key.strip_suffix(b"\n"))
        .unwrap_or(public_key);
    let key = Hex::<32>::parse(key).map_err(|_| ReceiptError::InvalidPublicKey)?;
    VerifyingKey::from_bytes(&key.0).map_err(|_| ReceiptError::InvalidPublicKey)
}

/// Verify a version 2 receipt with the trusted key's lowercase hex encoding and return its
/// payload. The protected header must hold exactly `alg = -19`; the polymorphic `-8`, a missing
/// or unprotected-only `alg`, a label in both headers and unknown labels are rejected. The
/// attached payload must be the RFC 8785 form of a valid payload, and the signature must pass
/// `verify_strict` over the Sig_structure of the bytes as received.
pub fn verify_eval(document: &[u8], public_key: &[u8]) -> Result<EvalPayload, ReceiptError> {
    let key = parse_key(public_key)?;
    if document.len() > MAX_EVAL_RECEIPT_BYTES {
        return Err(ReceiptError::InvalidReceipt);
    }
    let mut reader = cbor::Reader::new(document);
    if reader.expect(6) != Some(COSE_SIGN1_TAG) || reader.expect(4) != Some(4) {
        return Err(ReceiptError::InvalidReceipt);
    }
    let protected = reader.bytes().ok_or(ReceiptError::InvalidReceipt)?;
    let unprotected = reader.header_map().ok_or(ReceiptError::InvalidReceipt)?;
    let attached = reader.bytes().ok_or(ReceiptError::InvalidReceipt)?;
    let signature = reader.bytes().ok_or(ReceiptError::InvalidReceipt)?;
    if !reader.finished() {
        return Err(ReceiptError::InvalidReceipt);
    }

    let mut protected_reader = cbor::Reader::new(protected);
    let protected_map = protected_reader
        .header_map()
        .filter(|_| protected_reader.finished())
        .ok_or(ReceiptError::InvalidReceipt)?;
    if unprotected.iter().any(|(label, _)| {
        *label == HEADER_ALG || protected_map.iter().any(|(seen, _)| seen == label)
    }) {
        return Err(ReceiptError::HeaderConflict);
    }
    if unprotected
        .iter()
        .any(|(label, value)| *label != HEADER_KID || !matches!(value, cbor::Item::Bytes(_)))
    {
        return Err(ReceiptError::InvalidReceipt);
    }
    match protected_map.as_slice() {
        [(HEADER_ALG, cbor::Item::Int(ALG_ED25519))] => {}
        [(HEADER_ALG, cbor::Item::Int(_))] => return Err(ReceiptError::UnsupportedAlgorithm),
        _ => return Err(ReceiptError::UnsupportedAlgorithm),
    }

    let text = std::str::from_utf8(attached).map_err(|_| ReceiptError::InvalidReceipt)?;
    let wire = parse_json(text).map_err(|_| ReceiptError::InvalidReceipt)?;
    let payload = EvalPayload::deserialize(&wire).map_err(|_| ReceiptError::InvalidReceipt)?;
    if serde_json::to_value(&payload).map_err(|_| ReceiptError::Encoding)? != wire
        || payload.canonical_bytes()? != attached
        || !payload.valid()
    {
        return Err(ReceiptError::InvalidReceipt);
    }
    let signature: [u8; 64] = signature
        .try_into()
        .map_err(|_| ReceiptError::InvalidReceipt)?;
    key.verify_strict(
        &sig_structure(protected, attached),
        &Signature::from_bytes(&signature),
    )
    .map_err(|_| ReceiptError::BadSignature)?;
    Ok(payload)
}

/// Which receipt format a verified document used.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum ReceiptVersion {
    V1Json,
    V2Cose,
}

/// Verify either format: a tagged COSE_Sign1 document is read as version 2, anything else as
/// the version 1 JSON envelope.
pub fn verify_any(document: &[u8], public_key: &[u8]) -> Result<ReceiptVersion, ReceiptError> {
    if document.first() == Some(&0xd2) {
        verify_eval(document, public_key).map(|_| ReceiptVersion::V2Cose)
    } else {
        super::Receipt::verify_json(document, public_key).map(|_| ReceiptVersion::V1Json)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Shared with `tests/test_daemon_boundary.py`, so runners in either language agree.
    pub(super) const NCCI_LINE_VECTOR: &str = r#"{"units": 2, "beneficiary": "synthetic-beneficiary-é", "billing_provider": "synthetic-provider", "date": "2026-11-02", "setting": "practitioner", "code": "Y9061", "modifiers": ["XU"], "modifier_evidence": [{"related_line": 1, "modifier": "XU", "basis": "separate_structure"}], "abn_liability_shift_attempted": false}"#;
    const NCCI_LINE_VECTOR_SHA256: &str =
        "5fa9a0299780a84db39898829fb5579e59073dc36fe88e65e85415e59d00f854";

    /// Shared with `tests/test_daemon_boundary.py`, so runners in either language agree.
    const PAS_REQUEST_VECTOR: &str =
        "{\"resourceType\": \"Bundle\", \"type\": \"collection\", \"id\": \"synthetic-\u{e9}\"}\n";
    const PAS_REQUEST_VECTOR_SHA256: &str =
        "75c0ec8b24e1b59e3bc3652ff568092d80c666831c6b545de882c2037df47c1a";

    #[test]
    fn pas_request_digest_matches_the_pinned_vector() {
        assert_eq!(
            hex::encode(pas_request_digest(PAS_REQUEST_VECTOR)),
            PAS_REQUEST_VECTOR_SHA256
        );
        // The exact text is bound: the same JSON without its final newline differs.
        assert_ne!(
            pas_request_digest(PAS_REQUEST_VECTOR.trim_end()),
            pas_request_digest(PAS_REQUEST_VECTOR)
        );
    }

    #[test]
    fn ncci_line_digest_matches_the_pinned_vector() {
        let line: Value = serde_json::from_str(NCCI_LINE_VECTOR).unwrap();
        assert_eq!(
            hex::encode(ncci_line_digest(&line).unwrap()),
            NCCI_LINE_VECTOR_SHA256
        );
        // Member order and whitespace do not matter; every value does.
        let mut changed = line.clone();
        changed["modifier_evidence"][0]["related_line"] = Value::from(2);
        assert_ne!(
            ncci_line_digest(&changed).unwrap(),
            ncci_line_digest(&line).unwrap()
        );
        for refused in [
            Value::Array(vec![line.clone()]),
            serde_json::json!({"units": MAX_SAFE_INTEGER + 1}),
        ] {
            assert!(ncci_line_digest(&refused).is_err(), "{refused}");
        }
    }

    fn payload() -> EvalPayload {
        EvalPayload {
            schema_version: 2,
            engine_version: "0.2.0".to_owned(),
            engine_build: format!("medverify-daemon 0.2.0 test src-sha256:{}", "ab".repeat(32)),
            index_digest: [1; 32],
            policy_digest: eval_policy_digest(),
            run: "run-1".to_owned(),
            attempt: "attempt-1".to_owned(),
            quarter: "2026q4".to_owned(),
            checks: vec!["ncci".to_owned(), "pas".to_owned()],
            evaluated: [("ncci".to_owned(), 3), ("pas".to_owned(), 1)].into(),
            diagnostic_level: "L2".to_owned(),
            outcome: EvalOutcome::Fail,
            finding_codes: vec!["mue_line_exceeded".to_owned()],
            input_commitment: [3; 32],
            verdict_commitment: [4; 32],
            issued_at: 1_790_000_000,
            elapsed_us: 1234,
        }
    }

    fn key() -> (SigningKey, String) {
        let key = SigningKey::from_bytes(&[42; 32]);
        let public = hex::encode(key.verifying_key().to_bytes());
        (key, public)
    }

    /// Rebuild an envelope from parts, re-signing over whatever protected bytes are given.
    fn envelope(
        key: &SigningKey,
        protected: &[u8],
        unprotected: &[u8],
        attached: &[u8],
        tag: u64,
    ) -> Vec<u8> {
        let signature = key.sign(&sig_structure(protected, attached));
        let mut out = Vec::new();
        cbor::head(&mut out, 6, tag);
        cbor::head(&mut out, 4, 4);
        cbor::bytes(&mut out, protected);
        out.extend_from_slice(unprotected);
        cbor::bytes(&mut out, attached);
        cbor::bytes(&mut out, &signature.to_bytes());
        out
    }

    fn map(entries: &[(i64, i64)]) -> Vec<u8> {
        let mut out = Vec::new();
        cbor::head(&mut out, 5, entries.len() as u64);
        for &(label, value) in entries {
            cbor::int(&mut out, label);
            cbor::int(&mut out, value);
        }
        out
    }

    #[test]
    fn round_trip_has_the_expected_structure_and_signed_bytes() {
        let (key, public) = key();
        let document = sign_eval(&payload(), &key).unwrap();
        // Tag 18, a four-element array, and the protected header {1: -19}.
        assert_eq!(&document[..5], &[0xd2, 0x84, 0x43, 0xa1, 0x01]);
        assert_eq!(document[5], 0x32);
        assert_eq!(document[6], 0xa0);
        assert_eq!(
            verify_eval(&document, public.as_bytes()).unwrap(),
            payload()
        );
        assert_eq!(
            verify_any(&document, public.as_bytes()),
            Ok(ReceiptVersion::V2Cose)
        );
        let attached = payload().canonical_bytes().unwrap();
        let text = std::str::from_utf8(&attached).unwrap();
        assert!(text.starts_with(r#"{"attempt":"attempt-1","checks":["ncci","pas"]"#));
    }

    #[test]
    fn rejects_other_algorithms_and_header_placements() {
        let (key, public) = key();
        let attached = payload().canonical_bytes().unwrap();
        let empty = map(&[]);
        let cases = [
            (
                map(&[(1, ALG_EDDSA)]),
                empty.clone(),
                ReceiptError::UnsupportedAlgorithm,
            ),
            (map(&[]), empty.clone(), ReceiptError::UnsupportedAlgorithm),
            (Vec::new(), empty.clone(), ReceiptError::InvalidReceipt),
            (
                map(&[]),
                map(&[(1, ALG_ED25519)]),
                ReceiptError::HeaderConflict,
            ),
            (
                map(&[(1, ALG_ED25519)]),
                map(&[(1, ALG_ED25519)]),
                ReceiptError::HeaderConflict,
            ),
            (
                map(&[(1, ALG_ED25519)]),
                map(&[(1, ALG_EDDSA)]),
                ReceiptError::HeaderConflict,
            ),
            (
                map(&[(1, ALG_ED25519), (3, 0)]),
                empty.clone(),
                ReceiptError::UnsupportedAlgorithm,
            ),
            (
                map(&[(1, ALG_ED25519)]),
                map(&[(33, 1)]),
                ReceiptError::InvalidReceipt,
            ),
        ];
        for (protected, unprotected, expected) in cases {
            let document = envelope(&key, &protected, &unprotected, &attached, 18);
            assert_eq!(
                verify_eval(&document, public.as_bytes()),
                Err(expected),
                "{protected:02x?} {unprotected:02x?}"
            );
        }
        // A repeated label inside the protected map.
        let mut repeated = Vec::new();
        cbor::head(&mut repeated, 5, 2);
        for _ in 0..2 {
            cbor::int(&mut repeated, 1);
            cbor::int(&mut repeated, ALG_ED25519);
        }
        let document = envelope(&key, &repeated, &empty, &attached, 18);
        assert_eq!(
            verify_eval(&document, public.as_bytes()),
            Err(ReceiptError::InvalidReceipt)
        );
        // A non-minimal head for the algorithm value.
        let document = envelope(&key, &[0xa1, 0x01, 0x38, 0x12], &empty, &attached, 18);
        assert_eq!(
            verify_eval(&document, public.as_bytes()),
            Err(ReceiptError::InvalidReceipt)
        );
        // A kid in the unprotected header is allowed.
        let mut kid = Vec::new();
        cbor::head(&mut kid, 5, 1);
        cbor::int(&mut kid, 4);
        cbor::bytes(&mut kid, b"k1");
        let document = envelope(&key, &protected_header(), &kid, &attached, 18);
        assert!(verify_eval(&document, public.as_bytes()).is_ok());
        // A COSE_Sign (tag 98) or untagged envelope is not a COSE_Sign1 receipt.
        let document = envelope(&key, &protected_header(), &empty, &attached, 98);
        assert!(verify_eval(&document, public.as_bytes()).is_err());
    }

    #[test]
    fn rejects_noncanonical_or_inconsistent_payloads_and_any_bit_flip() {
        let (key, public) = key();
        let protected = protected_header();
        let empty = map(&[]);
        let canonical = payload().canonical_bytes().unwrap();
        let pretty = serde_json::to_vec_pretty(&payload()).unwrap();
        let document = envelope(&key, &protected, &empty, &pretty, 18);
        assert_eq!(
            verify_eval(&document, public.as_bytes()),
            Err(ReceiptError::InvalidReceipt)
        );
        let mut value: Value = serde_json::from_slice(&canonical).unwrap();
        for (field, replacement) in [
            ("outcome", serde_json::json!("pass")),
            ("diagnostic_level", serde_json::json!("L4")),
            ("checks", serde_json::json!(["pas", "ncci"])),
            ("run", serde_json::json!("task-17 chart")),
            ("schema_version", serde_json::json!(1)),
            ("finding_codes", serde_json::json!(["Has Prose"])),
        ] {
            let original = value[field].clone();
            value[field] = replacement;
            let bytes = serde_json_canonicalizer::to_vec(&value).unwrap();
            let document = envelope(&key, &protected, &empty, &bytes, 18);
            assert_eq!(
                verify_eval(&document, public.as_bytes()),
                Err(ReceiptError::InvalidReceipt),
                "{field}"
            );
            value[field] = original;
        }
        value["extra"] = serde_json::json!(true);
        let bytes = serde_json_canonicalizer::to_vec(&value).unwrap();
        let document = envelope(&key, &protected, &empty, &bytes, 18);
        assert!(verify_eval(&document, public.as_bytes()).is_err());

        let document = sign_eval(&payload(), &key).unwrap();
        for index in 0..document.len() {
            for bit in [0x01, 0x80] {
                let mut flipped = document.clone();
                flipped[index] ^= bit;
                assert!(
                    verify_eval(&flipped, public.as_bytes()).is_err(),
                    "byte {index} bit {bit:#x}"
                );
            }
        }
        assert!(verify_eval(&document[..document.len() - 1], public.as_bytes()).is_err());
        assert!(verify_eval(&[&document[..], &[0]].concat(), public.as_bytes()).is_err());
        let other = hex::encode(SigningKey::from_bytes(&[7; 32]).verifying_key().to_bytes());
        assert_eq!(
            verify_eval(&document, other.as_bytes()),
            Err(ReceiptError::BadSignature)
        );
    }

    #[test]
    fn rejects_a_noncanonical_signature_scalar() {
        let (key, public) = key();
        let document = sign_eval(&payload(), &key).unwrap();
        // Add the group order to S; verify_strict rejects the malleated signature.
        let order: [u8; 32] = [
            0xed, 0xd3, 0xf5, 0x5c, 0x1a, 0x63, 0x12, 0x58, 0xd6, 0x9c, 0xf7, 0xa2, 0xde, 0xf9,
            0xde, 0x14, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0x10,
        ];
        let start = document.len() - 32;
        let mut malleated = document.clone();
        let mut carry = 0u16;
        for i in 0..32 {
            let sum = u16::from(malleated[start + i]) + u16::from(order[i]) + carry;
            malleated[start + i] = sum as u8;
            carry = sum >> 8;
        }
        assert!(verify_eval(&malleated, public.as_bytes()).is_err());
    }

    #[test]
    fn a_pass_needs_work_in_every_selected_domain_and_lossless_numbers() {
        let (key, _) = key();
        let mut pass = payload();
        pass.outcome = EvalOutcome::Pass;
        pass.finding_codes.clear();
        assert!(sign_eval(&pass, &key).is_ok());
        for (domain, count) in [("ncci", 0), ("pas", 0)] {
            let mut empty = pass.clone();
            empty.evaluated.insert(domain.to_owned(), count);
            assert_eq!(sign_eval(&empty, &key), Err(ReceiptError::InvalidReceipt));
        }
        let mut missing = pass.clone();
        missing.evaluated.remove("pas");
        assert_eq!(sign_eval(&missing, &key), Err(ReceiptError::InvalidReceipt));
        let mut extra = pass.clone();
        extra.evaluated.insert("wiser".to_owned(), 1);
        assert_eq!(sign_eval(&extra, &key), Err(ReceiptError::InvalidReceipt));
        // A failing evaluation may report zero work; it is not a pass.
        let mut failed = payload();
        failed.evaluated.insert("ncci".to_owned(), 0);
        assert!(sign_eval(&failed, &key).is_ok());
        for mutate in [
            (|p: &mut EvalPayload| p.issued_at = MAX_SAFE_INTEGER + 1) as fn(&mut EvalPayload),
            |p| p.elapsed_us = u64::MAX,
            |p| p.quarter = "Q4".to_owned(),
            |p| p.engine_build = "medverify-daemon 0.2.0 test".to_owned(),
            |p| p.engine_build = "medverify-daemon src-sha256:short".to_owned(),
        ] {
            let mut invalid = pass.clone();
            mutate(&mut invalid);
            assert_eq!(sign_eval(&invalid, &key), Err(ReceiptError::InvalidReceipt));
        }
    }

    #[test]
    fn commitments_never_merge_distinct_large_integers() {
        let nonce = SecretNonce::from_bytes([9; 32]);
        let domain = b"MedVerify eval input v2\0";
        let first = serde_json::json!({"id": 9_007_199_254_740_993_u64});
        let second = serde_json::json!({"id": 9_007_199_254_740_992_u64});
        // The pinned serializer maps both to the same binary64, so such values are refused.
        assert_eq!(
            serde_json_canonicalizer::to_vec(&first).unwrap(),
            serde_json_canonicalizer::to_vec(&second).unwrap()
        );
        assert_eq!(
            eval_commitment(&nonce, domain, &first),
            Err(ReceiptError::Encoding)
        );
        assert_eq!(
            eval_commitment(&nonce, domain, &second),
            Err(ReceiptError::Encoding)
        );
        let negative = serde_json::json!([-9_007_199_254_740_992_i64]);
        assert_eq!(
            eval_commitment(&nonce, domain, &negative),
            Err(ReceiptError::Encoding)
        );
        let safe = serde_json::json!({"id": MAX_SAFE_INTEGER, "units": 1.5});
        assert!(eval_commitment(&nonce, domain, &safe).is_ok());
        // Exact request bytes keep every digit.
        let left = br#"{"id":9007199254740993}"#;
        let right = br#"{"id":9007199254740992}"#;
        assert_ne!(
            eval_commitment_bytes(&nonce, domain, left),
            eval_commitment_bytes(&nonce, domain, right)
        );
    }

    #[test]
    fn sign_refuses_an_invalid_payload() {
        let (key, _) = key();
        let mut invalid = payload();
        invalid.outcome = EvalOutcome::Pass;
        assert_eq!(sign_eval(&invalid, &key), Err(ReceiptError::InvalidReceipt));
    }
}
