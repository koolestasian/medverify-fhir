"""Offline verification of Layer 1 version 2 receipts, independent of the daemon's code.

A receipt is accepted only when:

- its bytes are one tagged COSE_Sign1 (CBOR tag 18) in minimal deterministic encoding, with no
  indefinite lengths, other tags, duplicate map keys or trailing bytes;
- the protected header is exactly {1: -19} (Ed25519, RFC 9864) and the unprotected header is
  empty or holds only a kid byte string;
- the Ed25519 signature over the Sig_structure ["Signature1", protected, h'', payload] verifies
  under the out-of-band public key with the strict rules of ed25519-dalek's `verify_strict`:
  canonical point encodings, neither the key nor R of small order, S below the group order,
  and the cofactorless equation compared on encodings;
- the attached payload is the RFC 8785 form of a well-formed receipt whose outcome agrees with
  its finding codes.

`check_opening` then opens the commitments from the daemon's trusted audit record: the input
commitment over the exact request bytes and the verdict commitment over the canonical
violation list.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from typing import Any

TAG_SIGN1 = 18
ALG_LABEL = 1
KID_LABEL = 4
ALG_ED25519 = -19
MAX_SAFE_INTEGER = (1 << 53) - 1
MAX_RECEIPT_BYTES = 16 * 1024
DOMAINS = ("cms_timeline", "ncci", "pas", "state_reviewer", "wiser")
LEVELS = ("L0", "L1", "L2", "L3")
PAYLOAD_FIELDS = frozenset({
    "schema_version", "engine_version", "engine_build", "index_digest", "policy_digest", "run", "attempt",
    "quarter", "checks", "evaluated", "diagnostic_level", "outcome", "finding_codes", "input_commitment",
    "verdict_commitment", "issued_at", "elapsed_us",
})
INPUT_DOMAIN = b"MedVerify eval input v2\x00"
VERDICT_DOMAIN = b"MedVerify eval verdict v2\x00"
TOKEN = re.compile(r"[A-Za-z0-9._-]{1,64}")
HEX64 = re.compile(r"[0-9a-f]{64}")
FINDING = re.compile(r"[a-z][a-z0-9_]{0,47}")
QUARTER = re.compile(r"[0-9]{4}q[1-4]")
VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")


class ReceiptInvalid(ValueError):
    """The receipt or its opening fails verification."""


# ---------------------------------------------------------------- strict CBOR


class _Reader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.at = 0

    def take(self, count: int) -> bytes:
        if self.at + count > len(self.data):
            raise ReceiptInvalid("truncated CBOR")
        chunk = self.data[self.at : self.at + count]
        self.at += count
        return chunk

    def head(self) -> tuple[int, int]:
        initial = self.take(1)[0]
        major, info = initial >> 5, initial & 0x1F
        if info < 24:
            return major, info
        if info > 27:
            raise ReceiptInvalid("indefinite or reserved CBOR length")
        width = 1 << (info - 24)
        value = int.from_bytes(self.take(width), "big")
        # Minimal encoding: each width is used only for values the narrower one cannot hold.
        floor = {1: 24, 2: 0x100, 4: 0x10000, 8: 0x100000000}[width]
        if value < floor:
            raise ReceiptInvalid("non-minimal CBOR head")
        return major, value

    def item(self, depth: int = 0) -> Any:
        if depth > 8:
            raise ReceiptInvalid("CBOR nested too deeply")
        major, value = self.head()
        if major == 0:
            return value
        if major == 1:
            return -1 - value
        if major == 2:
            return self.take(value)
        if major == 3:
            try:
                return self.take(value).decode("utf-8")
            except UnicodeDecodeError as error:
                raise ReceiptInvalid("CBOR text is not UTF-8") from error
        if major == 4:
            if value > 16:
                raise ReceiptInvalid("CBOR array too long")
            return [self.item(depth + 1) for _ in range(value)]
        if major == 5:
            if value > 16:
                raise ReceiptInvalid("CBOR map too long")
            result: dict[Any, Any] = {}
            for _ in range(value):
                key = self.item(depth + 1)
                if not isinstance(key, (int, str)) or key in result:
                    raise ReceiptInvalid("bad or repeated CBOR map key")
                result[key] = self.item(depth + 1)
            return result
        raise ReceiptInvalid("unexpected CBOR tag or simple value")


def _encode_head(major: int, value: int) -> bytes:
    if value < 24:
        return bytes([major << 5 | value])
    for info, width in ((24, 1), (25, 2), (26, 4), (27, 8)):
        if value < 1 << (8 * width):
            return bytes([major << 5 | info]) + value.to_bytes(width, "big")
    raise ValueError("CBOR value too large")


def sig_structure(protected: bytes, payload: bytes) -> bytes:
    context = b"Signature1"
    return (
        _encode_head(4, 4)
        + _encode_head(3, len(context)) + context
        + _encode_head(2, len(protected)) + protected
        + _encode_head(2, 0)
        + _encode_head(2, len(payload)) + payload
    )


# ---------------------------------------------------------------- Ed25519, strict


P = 2**255 - 19
L = 2**252 + 27742317777372353535851937790883648493
D = (-121665 * pow(121666, P - 2, P)) % P
SQRT_M1 = pow(2, (P - 1) // 4, P)
Point = tuple[int, int, int, int]
IDENTITY: Point = (0, 1, 1, 0)


def _add(p: Point, q: Point) -> Point:
    x1, y1, z1, t1 = p
    x2, y2, z2, t2 = q
    a = (y1 - x1) * (y2 - x2) % P
    b = (y1 + x1) * (y2 + x2) % P
    c = 2 * t1 * t2 * D % P
    d = 2 * z1 * z2 % P
    e, f, g, h = b - a, d - c, d + c, b + a
    return (e * f % P, g * h % P, f * g % P, e * h % P)


def _mul(scalar: int, point: Point) -> Point:
    result = IDENTITY
    while scalar:
        if scalar & 1:
            result = _add(result, point)
        point = _add(point, point)
        scalar >>= 1
    return result


def _encode(point: Point) -> bytes:
    x, y, z, _ = point
    inverse = pow(z, P - 2, P)
    x, y = x * inverse % P, y * inverse % P
    return (y | (x & 1) << 255).to_bytes(32, "little")


def _decode(data: bytes) -> Point:
    if len(data) != 32:
        raise ReceiptInvalid("Ed25519 point must be 32 bytes")
    value = int.from_bytes(data, "little")
    sign, y = value >> 255, value & ((1 << 255) - 1)
    if y >= P:
        raise ReceiptInvalid("non-canonical Ed25519 point")
    u, v = (y * y - 1) % P, (D * y * y + 1) % P
    x = u * pow(v, 3, P) * pow(u * pow(v, 7, P), (P - 5) // 8, P) % P
    if v * x * x % P == (-u) % P:
        x = x * SQRT_M1 % P
    elif v * x * x % P != u:
        raise ReceiptInvalid("Ed25519 point is not on the curve")
    if x == 0 and sign:
        raise ReceiptInvalid("non-canonical Ed25519 point")
    if x & 1 != sign:
        x = P - x
    return (x, y, 1, x * y % P)


def _small_order(point: Point) -> bool:
    return _encode(_mul(8, point)) == _encode(IDENTITY)


BASE = _decode((4 * pow(5, P - 2, P) % P).to_bytes(32, "little"))


def verify_strict(public_key: bytes, message: bytes, signature: bytes) -> None:
    if len(signature) != 64:
        raise ReceiptInvalid("Ed25519 signature must be 64 bytes")
    key = _decode(public_key)
    r_bytes, s = signature[:32], int.from_bytes(signature[32:], "little")
    if s >= L:
        raise ReceiptInvalid("non-canonical signature scalar")
    r = _decode(r_bytes)
    if _small_order(key) or _small_order(r):
        raise ReceiptInvalid("weak Ed25519 key or signature point")
    k = int.from_bytes(hashlib.sha512(r_bytes + public_key + message).digest(), "little") % L
    expected = _add(_mul(s, BASE), _mul(L - k, key))
    if _encode(expected) != r_bytes:
        raise ReceiptInvalid("signature does not verify")


# ---------------------------------------------------------------- payload


def canonical_json(value: Any) -> bytes:
    """RFC 8785 for values without floating point: sorted keys by UTF-16 code units, no spaces."""

    def check(item: Any) -> None:
        if isinstance(item, bool) or item is None or isinstance(item, str):
            return
        if isinstance(item, int):
            if abs(item) > MAX_SAFE_INTEGER:
                raise ReceiptInvalid("integer beyond 2^53 - 1")
            return
        if isinstance(item, list):
            for element in item:
                check(element)
            return
        if isinstance(item, dict):
            for element in item.values():
                check(element)
            return
        raise ReceiptInvalid(f"unsupported JSON value {type(item).__name__}")

    check(value)

    def sort(item: Any) -> Any:
        if isinstance(item, dict):
            return {key: sort(item[key]) for key in sorted(item, key=lambda k: k.encode("utf-16-be"))}
        if isinstance(item, list):
            return [sort(element) for element in item]
        return item

    return json.dumps(sort(value), separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ReceiptInvalid("repeated JSON key")
        result[key] = value
    return result


def _refuse(what: str) -> Any:
    def refuse(text: str) -> Any:
        raise ReceiptInvalid(what)

    return refuse


def strict_json(data: bytes, *, floats: bool = False) -> Any:
    """Parse JSON refusing repeated keys and non-finite numbers, and floats unless allowed."""
    try:
        return json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_no_duplicates,
            parse_float=float if floats else _refuse("floating point number"),
            parse_constant=_refuse("non-finite number"),
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ReceiptInvalid("not JSON") from error


def _validate_payload(payload: Any) -> None:
    if not isinstance(payload, dict) or set(payload) != PAYLOAD_FIELDS:
        raise ReceiptInvalid("payload fields differ from schema version 2")
    p = payload

    def ok(condition: bool, what: str) -> None:
        if not condition:
            raise ReceiptInvalid(f"invalid payload {what}")

    ok(p["schema_version"] == 2 and not isinstance(p["schema_version"], bool), "schema_version")
    ok(isinstance(p["engine_version"], str) and VERSION.fullmatch(p["engine_version"]) is not None, "engine_version")
    build = p["engine_build"]
    ok(isinstance(build, str) and 1 <= len(build) <= 160 and " src-sha256:" in build
       and HEX64.fullmatch(build.rsplit(" src-sha256:", 1)[1]) is not None, "engine_build")
    for key in ("index_digest", "policy_digest", "input_commitment", "verdict_commitment"):
        ok(isinstance(p[key], str) and HEX64.fullmatch(p[key]) is not None, key)
    for key in ("run", "attempt"):
        ok(isinstance(p[key], str) and TOKEN.fullmatch(p[key]) is not None, key)
    ok(isinstance(p["quarter"], str) and QUARTER.fullmatch(p["quarter"]) is not None, "quarter")
    checks = p["checks"]
    ok(isinstance(checks, list) and bool(checks) and all(isinstance(c, str) and c in DOMAINS for c in checks)
       and checks == sorted(set(checks)), "checks")
    evaluated = p["evaluated"]
    ok(isinstance(evaluated, dict) and sorted(evaluated) == checks
       and all(isinstance(v, int) and not isinstance(v, bool) and 0 <= v for v in evaluated.values()), "evaluated")
    ok(p["diagnostic_level"] in LEVELS, "diagnostic_level")
    codes = p["finding_codes"]
    ok(isinstance(codes, list) and len(codes) <= 64 and codes == sorted(set(codes))
       and all(isinstance(c, str) and FINDING.fullmatch(c) for c in codes), "finding_codes")
    for key in ("issued_at", "elapsed_us"):
        ok(isinstance(p[key], int) and not isinstance(p[key], bool) and 0 <= p[key] <= MAX_SAFE_INTEGER, key)
    outcome = p["outcome"]
    ok(outcome in ("pass", "fail", "error"), "outcome")
    if outcome == "pass":
        ok(not codes and all(v > 0 for v in evaluated.values()), "pass without work or with findings")
    if outcome == "fail":
        ok(bool(codes), "fail without findings")


@dataclass(frozen=True)
class VerifiedReceipt:
    sha256: str
    payload: dict[str, Any]
    kid: bytes | None


def verify_receipt(data: bytes, public_key: bytes) -> VerifiedReceipt:
    """Verify one receipt as received; raise ReceiptInvalid on any deviation."""
    if len(data) > MAX_RECEIPT_BYTES:
        raise ReceiptInvalid("receipt too large")
    reader = _Reader(data)
    major, tag = reader.head()
    if major != 6 or tag != TAG_SIGN1:
        raise ReceiptInvalid("not a tagged COSE_Sign1")
    structure = reader.item()
    if reader.at != len(data):
        raise ReceiptInvalid("trailing bytes after the receipt")
    if not isinstance(structure, list) or len(structure) != 4:
        raise ReceiptInvalid("COSE_Sign1 must have four elements")
    protected, unprotected, payload, signature = structure
    if not all(isinstance(x, bytes) for x in (protected, payload, signature)) or not isinstance(unprotected, dict):
        raise ReceiptInvalid("COSE_Sign1 element types")
    inner = _Reader(protected)
    header = inner.item()
    if inner.at != len(protected) or header != {ALG_LABEL: ALG_ED25519} or isinstance(header.get(ALG_LABEL), bool):
        raise ReceiptInvalid("protected header must be exactly alg -19")
    if set(unprotected) - {KID_LABEL} or (KID_LABEL in unprotected and not isinstance(unprotected[KID_LABEL], bytes)):
        raise ReceiptInvalid("unprotected header may hold only a kid")
    verify_strict(public_key, sig_structure(protected, payload), signature)
    parsed = strict_json(payload)
    if canonical_json(parsed) != payload:
        raise ReceiptInvalid("payload is not in RFC 8785 form")
    _validate_payload(parsed)
    return VerifiedReceipt(hashlib.sha256(data).hexdigest(), parsed, unprotected.get(KID_LABEL))


def load_public_key(text: str) -> bytes:
    value = text.removesuffix("\n")
    if not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ReceiptInvalid("public key must be 64 lowercase hexadecimal characters")
    key = bytes.fromhex(value)
    point = _decode(key)
    if _small_order(point):
        raise ReceiptInvalid("weak public key")
    return key


def check_opening(receipt: VerifiedReceipt, opening_bytes: bytes) -> dict[str, Any]:
    """Open both commitments from the trusted audit record; return the opened request and verdict."""
    opening = strict_json(opening_bytes)
    if not isinstance(opening, dict) or set(opening) != {"receipt_sha256", "nonce", "request_body", "verdict"}:
        raise ReceiptInvalid("opening fields")
    if opening["receipt_sha256"] != receipt.sha256:
        raise ReceiptInvalid("opening belongs to another receipt")
    nonce_hex = opening["nonce"]
    if not isinstance(nonce_hex, str) or HEX64.fullmatch(nonce_hex) is None:
        raise ReceiptInvalid("opening nonce")
    nonce = bytes.fromhex(nonce_hex)
    body = opening["request_body"]
    if not isinstance(body, str):
        raise ReceiptInvalid("opening request body")
    body_bytes = body.encode("utf-8")
    input_mac = hmac.new(nonce, INPUT_DOMAIN + body_bytes, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(input_mac, receipt.payload["input_commitment"]):
        raise ReceiptInvalid("input commitment does not open")
    verdict_mac = hmac.new(nonce, VERDICT_DOMAIN + canonical_json(opening["verdict"]), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(verdict_mac, receipt.payload["verdict_commitment"]):
        raise ReceiptInvalid("verdict commitment does not open")
    verdict = opening["verdict"]
    codes = sorted({v["code"] for v in verdict}) if isinstance(verdict, list) else None
    if codes != receipt.payload["finding_codes"]:
        raise ReceiptInvalid("opened verdict disagrees with the receipt's finding codes")
    request = strict_json(body_bytes, floats=True)
    if not isinstance(request, dict) or request.get("run") != receipt.payload["run"] or request.get("attempt") != receipt.payload["attempt"]:
        raise ReceiptInvalid("opened request names another run or attempt")
    return {"request": request, "verdict": verdict}
