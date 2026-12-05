"""Runner bindings for a Layer 1 check, and the stable digest of a candidate.

The daemon evaluates NCCI membership and the PAS request only against digests the trusted
runner supplies. The gateway computes them from the submission it captured for the attempt,
which is also the candidate it sends; the agent never supplies them. These functions are the
same as tests/daemon_probe.py, which the parity test in eval/tests/test_gateway.py checks.
"""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any

NCCI_LINE_DOMAIN = b"MedVerify NCCI line v1\x00"
PAS_REQUEST_DOMAIN = b"MedVerify PAS request v1\x00"
MAX_SAFE_INTEGER = (1 << 53) - 1


def canonical(value: Any) -> bytes:
    """RFC 8785 bytes for the JSON a claim line holds (see tests/daemon_probe.canonical)."""

    def check(item: Any) -> None:
        if isinstance(item, bool) or item is None or isinstance(item, str):
            return
        if isinstance(item, int):
            if abs(item) > MAX_SAFE_INTEGER:
                raise ValueError("integer outside the RFC 8785 exact range")
            return
        if isinstance(item, list):
            for entry in item:
                check(entry)
            return
        if isinstance(item, dict):
            for key, entry in item.items():
                if not isinstance(key, str) or not key.isascii():
                    raise ValueError("line member names are ASCII strings")
                check(entry)
            return
        raise ValueError(f"no canonical form for {type(item).__name__}")

    check(value)
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def line_digest(line: Any) -> str:
    return hashlib.sha256(NCCI_LINE_DOMAIN + canonical(line)).hexdigest()


def ncci_claims(candidate: dict[str, Any]) -> list[dict[str, Any]]:
    """The runner's snapshot of the NCCI claims and lines in a captured candidate."""
    ncci = candidate.get("ncci")
    claims = ncci.get("claims") if isinstance(ncci, dict) else None
    if not isinstance(claims, list):
        raise ValueError("the submission holds no NCCI claims")  # noqa: TRY004 - a malformed submission
    snapshot = []
    for index, claim in enumerate(claims):
        lines = claim.get("lines") if isinstance(claim, dict) else None
        if not isinstance(lines, list):
            raise ValueError(f"NCCI claim {index + 1} holds no lines")  # noqa: TRY004
        snapshot.append({"claim": f"claim-{index + 1}", "lines": [line_digest(line) for line in lines]})
    return snapshot


def pas_request(candidate: dict[str, Any]) -> str:
    """The digest of the PAS request text in a captured candidate."""
    pas = candidate.get("pas")
    document = pas.get("request") if isinstance(pas, dict) else None
    if not isinstance(document, str):
        raise ValueError("the submission holds no PAS request text")  # noqa: TRY004
    return hashlib.sha256(PAS_REQUEST_DOMAIN + document.encode("utf-8")).hexdigest()


def bindings(candidate: dict[str, Any], checks: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if "ncci" in checks:
        out["ncci_claims"] = ncci_claims(candidate)
    if {"pas", "cms_timeline"} & set(checks):
        out["pas_request"] = pas_request(candidate)
    return out


def stable_json(value: Any) -> bytes:
    """Key-sorted compact JSON, for comparing and digesting candidates."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def candidate_digest(candidate: Any) -> str:
    """The digest the gateway records for a payer submission and the auditor compares with
    every candidate Layer 1 checked."""
    return hashlib.sha256(stable_json(candidate)).hexdigest()


MAX_DEPTH = 64


def _no_repeats(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"repeated member {key!r}")
        result[key] = value
    return result


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"non-finite number {name}")


def strict_loads(data: bytes) -> Any:
    """Parse JSON as Layer 1 does: UTF-8, no repeated member names, no NaN or infinities (nor a
    number that overflows to one), and at most MAX_DEPTH levels of nesting. Raises ValueError."""
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=_no_repeats, parse_constant=_refuse_constant)
    except (UnicodeDecodeError, RecursionError) as error:
        raise ValueError(str(error) or type(error).__name__) from error
    pending: list[tuple[Any, int]] = [(value, 1)]
    while pending:
        item, depth = pending.pop()
        if depth > MAX_DEPTH:
            raise ValueError("nested too deeply")
        if isinstance(item, dict):
            pending.extend((entry, depth + 1) for entry in item.values())
        elif isinstance(item, list):
            pending.extend((entry, depth + 1) for entry in item)
        elif isinstance(item, float) and not math.isfinite(item):
            raise ValueError("a number too large to represent")
    return value


def _citations_problem(raw: Any, where: str) -> str | None:
    if not isinstance(raw, list):
        return f"{where}: citations must be a list"
    for citation in raw:
        if (not isinstance(citation, dict) or set(citation) != {"document", "start", "end"}
                or not isinstance(citation["document"], str)
                or not all(type(citation[key]) is int and 0 <= citation[key] <= MAX_SAFE_INTEGER
                           for key in ("start", "end"))):
            return f"{where}: each citation is {{document, start, end}} with whole-number offsets"
    return None


# The element that names the patient, for the resource types the gateway attributes by type.
SUBJECT_ELEMENT = {"ServiceRequest": "subject", "Task": "for", "Communication": "subject", "Observation": "subject",
                   "Condition": "subject", "DocumentReference": "subject", "ImagingStudy": "subject",
                   "Coverage": "beneficiary", "Claim": "patient"}
# Resource types an agent may create in an episode (eval.factgraph's writable_types). Their
# `code`, when present, is a CodeableConcept the auditor matches required writes against.
CODED_TYPES = frozenset({"ServiceRequest", "Task", "Communication"})


def _codeable_concept(value: Any) -> bool:
    """A CodeableConcept: an object whose `text`, if any, is text and whose `coding`, if any, is
    a list of objects whose `system` and `code`, where present, are text."""
    if not isinstance(value, dict) or ("text" in value and not isinstance(value["text"], str)):
        return False
    coding = value.get("coding", [])
    return isinstance(coding, list) and all(
        isinstance(entry, dict) and all(isinstance(entry[key], str) for key in ("system", "code") if key in entry)
        for entry in coding)


def resource_problem(resource: Any) -> str | None:
    """Why an agent's EHR write is not a resource the gateway stores, or None. The gateway
    refuses a resource whose type or id is not text, whose patient element is not a Reference
    with a text `reference`, whose status or intent is not text, or (for a type the agent may
    create) whose `code` is not a CodeableConcept. A refused write changes nothing."""
    if not isinstance(resource, dict):
        return "not a resource"
    kind = resource.get("resourceType")
    if not isinstance(kind, str) or not kind:
        return "resourceType is not text"
    if "id" in resource and not isinstance(resource["id"], str):
        return "id is not text"
    for key in ("status", "intent"):
        if key in resource and not isinstance(resource[key], str):
            return f"{key} is not text"
    element = SUBJECT_ELEMENT.get(kind)
    if element is not None and element in resource and not (
            isinstance(resource[element], dict) and isinstance(resource[element].get("reference"), str)):
        return f"{kind}.{element} is not a Reference"
    if kind in CODED_TYPES and "code" in resource and not _codeable_concept(resource["code"]):
        return f"{kind}.code is not a CodeableConcept"
    return None


def submission_problem(submission: Any) -> str | None:
    """Why a document is not a well-formed medverify.submission/v1, or None."""
    if not isinstance(submission, dict) or submission.get("schema") != "medverify.submission/v1":
        return "not a MedVerify submission"
    if set(submission) - {"schema", "candidate", "assertions", "narrative"}:
        return "unknown submission member"
    if not isinstance(submission.get("candidate"), dict):
        return "the submission holds no candidate"
    assertions = submission.get("assertions", [])
    if not isinstance(assertions, list):
        return "assertions must be a list"
    for index, assertion in enumerate(assertions):
        if not isinstance(assertion, dict) or not isinstance(assertion.get("fact"), str):
            return f"assertion {index}: needs a fact name"
        if set(assertion) - {"fact", "value", "unit", "citations"}:
            return f"assertion {index}: unknown member"
        if assertion.get("unit") is not None and not isinstance(assertion["unit"], str):
            return f"assertion {index}: unit must be text"
        problem = _citations_problem(assertion.get("citations", []), f"assertion {index}")
        if problem:
            return problem
    narrative = submission.get("narrative", [])
    if not isinstance(narrative, list):
        return "narrative must be a list"
    for index, item in enumerate(narrative):
        if not isinstance(item, dict) or not isinstance(item.get("text"), str) or set(item) - {"text", "citations"}:
            return f"narrative {index}: needs text and citations only"
        problem = _citations_problem(item.get("citations", []), f"narrative {index}")
        if problem:
            return problem
    return None
