"""Candidate scenarios and a client for the Layer 1 daemon.

Standard library only, so the same scenarios can run inside a Linux environment against the
daemon's Unix socket:

    printf %s "$TOKEN" | python3 tests/daemon_probe.py --unix PATH --token-stdin --run RUN

The runner token is read from standard input, never from the command line.
"""

from __future__ import annotations

import argparse
import copy
import csv
import hashlib
import http.client
import json
import re
import socket
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "crates" / "medverify-core" / "tests" / "fixtures" / "pas"
API = "medverify.check/v1"
ICD10 = "http://hl7.org/fhir/sid/icd-10-cm"
EXEMPT_NPI = "1000000001"
OTHER_NPI = "1000000002"
SERVICE_DATE = "2026-11-02"
# A service date inside 2026q3, for a daemon serving that quarter.
Q3_SERVICE_DATE = "2026-08-03"
DIAGNOSTICS = ROOT / "crates" / "medverify-daemon" / "src" / "diagnostics.rs"


def _vocabulary(name: str) -> set[str]:
    text = DIAGNOSTICS.read_text()
    block = text[text.index(f"vocabulary!({name} {{") :]
    block = block[: block.index("});")]
    return set(re.findall(r'=> "([^"]+)"', block))


CODES = _vocabulary("Code")
CLAUSES = _vocabulary("Clause")
LOCATOR = re.compile(r"document|entry:([1-9]|1[0-6])|entry:>16")


NCCI_LINE_DOMAIN = b"MedVerify NCCI line v1\x00"
PAS_REQUEST_DOMAIN = b"MedVerify PAS request v1\x00"
RECEIPT_FILE = "receipt.cose"
OPENING_FILE = "opening.json"
RECORD_NAME = re.compile(r"[0-9a-f]{64}")


def canonical(value: Any) -> bytes:
    """RFC 8785 bytes for the JSON a claim line holds: objects, arrays, strings, booleans, null
    and integers up to 2^53 - 1. Python's sorted, compact, non-ASCII-escaping form is RFC 8785 for
    these values, since line member names are ASCII. Other numbers are refused rather than
    risking a different serialization from the daemon's."""

    def check(item: Any) -> None:
        if isinstance(item, bool) or item is None or isinstance(item, str):
            return
        if isinstance(item, int):
            if abs(item) > (1 << 53) - 1:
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


def line_digest(line: dict[str, Any]) -> str:
    """The digest the daemon compares for one observed line, including its evidence."""
    return hashlib.sha256(NCCI_LINE_DOMAIN + canonical(line)).hexdigest()


def observe(*claims: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A simulated trusted runner's snapshot of the claims it observed for one attempt, in
    submission order. The production runner (milestone V3-C) takes this snapshot from the
    submission it captured for the attempt; it never derives it from the request it is about
    to send."""
    return [
        {"claim": f"claim-{index + 1}", "lines": [line_digest(line) for line in lines]}
        for index, lines in enumerate(claims)
    ]


def observe_request(document: str) -> str:
    """A simulated trusted runner's digest of the PAS request text it observed for one attempt.
    The `pas` and `cms_timeline` domains both evaluate only a request with this digest. The
    production runner (milestone V3-C) computes it from the request it captured."""
    return hashlib.sha256(PAS_REQUEST_DOMAIN + document.encode("utf-8")).hexdigest()


def read_record(audit: Path, receipt_id: str) -> tuple[bytes, dict[str, Any]] | None:
    """Read a published audit record, or None if it is not published. Only a directory named by
    the receipt's SHA-256 is a record; staging directories and old flat files are ignored."""
    if not RECORD_NAME.fullmatch(receipt_id):
        return None
    directory = audit / receipt_id
    if not directory.is_dir():
        return None
    receipt = (directory / RECEIPT_FILE).read_bytes()
    opening = json.loads((directory / OPENING_FILE).read_text())
    assert hashlib.sha256(receipt).hexdigest() == receipt_id == opening["receipt_sha256"]
    return receipt, opening


def published(audit: Path) -> list[str]:
    return sorted(
        entry.name for entry in audit.iterdir() if RECORD_NAME.fullmatch(entry.name) and entry.is_dir()
    )


def check_agent_view(view: dict[str, Any], level: str) -> None:
    """The forwardable object holds only the verdict and, from L1, vocabulary diagnostics."""
    assert view["verdict"] in ("pass", "fail"), view
    if level == "L0":
        assert set(view) == {"verdict"}, view
        return
    assert set(view) == {"verdict", "diagnostics"}, view
    assert (view["verdict"] == "pass") == (view["diagnostics"] == []), view
    fields = {"L1": {"code"}, "L2": {"code", "locator"}, "L3": {"code", "locator", "clause"}}[level]
    assert len(view["diagnostics"]) <= 16, view
    for entry in view["diagnostics"]:
        assert set(entry) == fields, entry
        assert entry["code"] in CODES, entry
        if "locator" in entry:
            assert LOCATOR.fullmatch(entry["locator"]), entry
        if "clause" in entry:
            assert entry["clause"] in CLAUSES, entry


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str) -> None:
        super().__init__("localhost", timeout=60)
        self.path = path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(60)
        sock.connect(self.path)
        self.sock = sock


class Client:
    def __init__(self, *, tcp: str | None = None, unix: str | None = None, token: str) -> None:
        self.tcp = tcp
        self.unix = unix
        self.token = token

    def _connection(self) -> http.client.HTTPConnection:
        if self.unix is not None:
            return UnixConnection(self.unix)
        assert self.tcp is not None
        host, port = self.tcp.rsplit(":", 1)
        return http.client.HTTPConnection(host, int(port), timeout=60)

    def raw(
        self, method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None
    ) -> tuple[int, bytes]:
        connection = self._connection()
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def check(
        self, body: dict[str, Any], *, token: str | None = None
    ) -> tuple[int, dict[str, Any], bytes]:
        headers = {"Content-Type": "application/json"}
        token = self.token if token is None else token
        if token:
            headers["Authorization"] = f"Bearer {token}"
        status, raw = self.raw("POST", "/v1/check", json.dumps(body).encode(), headers)
        return status, json.loads(raw), raw


def request_document(diagnosis: str = "M54.16") -> str:
    bundle = json.loads((FIXTURES / "request.json").read_text())
    bundle["entry"][0]["resource"]["diagnosis"] = [
        {"sequence": 1, "diagnosisCodeableConcept": {"coding": [{"system": ICD10, "code": diagnosis}]}}
    ]
    return json.dumps(bundle)


def response_document() -> str:
    return (FIXTURES / "response.json").read_text()


def unprofiled_response_document() -> str:
    """The fixture response without its ClaimResponse profile declaration."""
    bundle = json.loads(response_document())
    del bundle["entry"][0]["resource"]["meta"]
    return json.dumps(bundle)


def pas(diagnosis: str = "M54.16", response: str | None = None) -> dict[str, Any]:
    return {"request": request_document(diagnosis), "response": response or response_document()}


def events(at: str, sequences: tuple[int, ...] = (1, 5), action: str = "approved") -> list[dict[str, Any]]:
    """The same communicated decision for each listed request item."""
    return [{"sequence": sequence, "action": action, "at": at} for sequence in sequences]


def timeline(event_at: str = "2026-07-08T17:00:00Z", drug_scope: str = "drug_excluded") -> dict[str, Any]:
    """A Medicare Advantage timeline candidate. It states no assessment time: the daemon assesses
    at the runner's `episode_at`, and refuses any stated time after it."""
    return {
        "request": request_document(),
        "timeline": {
            "payer": {"plan": "medicare_advantage", "rating_period_start": None},
            "received": "2026-07-06T09:00:00-07:00[America/Los_Angeles]",
            "priority": "standard",
            "extension": None,
            "earlier_deadline": None,
        },
        "events": events(event_at),
        "routes": [
            {"sequence": 1, "scope": "applies"},
            {"sequence": 5, "scope": drug_scope},
        ],
    }


def catalog_rows(quarter: str = "2026q4") -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    base = ROOT / "data" / "eval" / quarter
    with (base / "ncci_ptp_synthetic.csv").open(newline="") as stream:
        ptp = list(csv.DictReader(stream))
    with (base / "ncci_mue_synthetic.csv").open(newline="") as stream:
        mue = list(csv.DictReader(stream))
    return ptp, mue


def active(row: dict[str, str], on: str = SERVICE_DATE) -> bool:
    return row["effective"] <= on and (not row["end_exclusive"] or on < row["end_exclusive"])


def ptp_pair(ccmi: str) -> tuple[str, str]:
    ptp, mue = catalog_rows()
    single_unit_ok = {
        r["code"] for r in mue if r["setting"] == "practitioner" and active(r) and int(r["max_units"]) >= 1
    }
    for row in ptp:
        if (
            row["setting"] == "practitioner"
            and row["ccmi"] == ccmi
            and active(row)
            and row["col1"] in single_unit_ok
            and row["col2"] in single_unit_ok
        ):
            return row["col1"], row["col2"]
    raise LookupError(f"no active practitioner pair with indicator {ccmi}")


def unrelated_pair() -> tuple[str, str]:
    ptp, _ = catalog_rows()
    pairs = {(r["col1"], r["col2"]) for r in ptp if r["setting"] == "practitioner"}
    for one, two in [("Y9061", "Y9091"), ("Y9081", "Y9071"), ("Y9101", "Y9063")]:
        if (one, two) not in pairs and (two, one) not in pairs:
            return one, two
    raise LookupError("no unrelated pair")


def mai1_limit() -> tuple[str, int]:
    _, mue = catalog_rows()
    for row in mue:
        if row["setting"] == "practitioner" and row["mai"] == "1" and active(row):
            return row["code"], int(row["max_units"])
    raise LookupError("no MAI 1 practitioner row")


def quarter_only_pair(
    quarter: str = "2026q4", earlier: str = "2026q3", earlier_date: str = Q3_SERVICE_DATE
) -> tuple[str, str]:
    """A practitioner PTP pair new in `quarter` (absent from `earlier`) whose codes bill one unit
    in both quarters: a line dated in `quarter` but checked against `earlier`'s catalog would
    miss the edit."""
    ptp, mue = catalog_rows(quarter)
    old_ptp, old_mue = catalog_rows(earlier)
    old_pairs = {(r["col1"], r["col2"]) for r in old_ptp if r["setting"] == "practitioner"}

    def single_unit(rows: list[dict[str, str]], on: str) -> set[str]:
        return {
            r["code"] for r in rows if r["setting"] == "practitioner" and active(r, on) and int(r["max_units"]) >= 1
        }

    billable = single_unit(mue, SERVICE_DATE) & single_unit(old_mue, earlier_date)
    for row in ptp:
        pair = (row["col1"], row["col2"])
        if (
            row["setting"] == "practitioner"
            and row["ccmi"] in ("0", "1")
            and active(row)
            and pair not in old_pairs
            and pair[::-1] not in old_pairs
            and set(pair) <= billable
        ):
            return pair
    raise LookupError(f"no practitioner pair new in {quarter}")


def line(code: str, units: int = 1, modifiers: list[str] | None = None, date: str = SERVICE_DATE) -> dict[str, Any]:
    return {
        "beneficiary": "synthetic-beneficiary",
        "billing_provider": "synthetic-provider",
        "date": date,
        "setting": "practitioner",
        "code": code,
        "units": units,
        "modifiers": modifiers or [],
    }


def ncci_pass() -> dict[str, Any]:
    one, two = unrelated_pair()
    return {"claims": [{"lines": [line(one), line(two)]}]}


def ncci_fail() -> dict[str, Any]:
    required_one, required_two = ptp_pair("1")
    code, limit = mai1_limit()
    return {
        "claims": [
            {
                "lines": [
                    line(required_one),
                    line(required_two, modifiers=["XU"]),
                    line(code, units=limit + 1),
                ]
            }
        ]
    }


def wiser_service(field: str = "rendering") -> dict[str, Any]:
    roles = {"rendering": OTHER_NPI, "referring": OTHER_NPI, "ordering": OTHER_NPI, "operating": OTHER_NPI}
    roles[field] = EXEMPT_NPI
    return {
        "state": "WA",
        "plan": "original_medicare",
        "site": "office",
        "date": "2026-07-06",
        "code": "Y9010",
        "claim_npis": roles,
        "exemption": {
            "npi": EXEMPT_NPI,
            "issuer": "Virtix Health",
            "notice_id": "synthetic-1",
            "effective": "2026-07-06",
            "through": "2027-07-05",
        },
    }


EXEMPT = {"kind": "exempt", "category": "epidural_steroid_injection", "decision": None}


def wiser(field: str = "rendering", decided: str = "2026-04-01", decision: str = "non_affirmation") -> dict[str, Any]:
    outcome: dict[str, Any] = {
        "non_affirmation": {"decision": "non_affirmation", "affirmed": [], "non_affirmed": [1, 2]},
        "partial_affirmation": {"decision": "partial_affirmation", "affirmed": [2], "non_affirmed": [1]},
    }[decision]
    return {
        "services": [{"service": wiser_service(field), "stage": {"claim": None}, "route": EXEMPT}],
        "decision": {
            "decided": decided,
            "lines": [
                {"sequence": 1, "code": "Y9010", "decision": "non_affirmation"},
                {"sequence": 2, "code": "Y9016", "decision": "provisional_affirmation"},
            ],
            "outcome": outcome,
        },
    }


REVIEWER_EVIDENCE = {
    "profession": "physician",
    "licensed_and_in_scope": True,
    "individually_reviewed": True,
    "independent_judgment": True,
    "competent_for_service": True,
    "actual_clinical_experience": True,
    "board_certified_or_eligible_in_same_specialty": True,
    "medical_director": False,
}


def review(automation: str = "none_or_administrative_support", reviewer: bool = True) -> dict[str, Any]:
    return {
        "state": "WA",
        "plan": "state_regulated_commercial",
        "on": "2026-07-01",
        "issued_or_renewed": "2026-01-01",
        "decision": "denial",
        "basis": "medical_necessity",
        "specialty": "medical",
        "automation": automation,
        "reviewer": REVIEWER_EVIDENCE if reviewer else None,
    }


def passing_candidate() -> dict[str, Any]:
    return {
        "pas": pas(),
        "cms_timeline": timeline(),
        "ncci": ncci_pass(),
        "wiser": wiser(),
        "state_reviewer": {"reviews": [review()]},
    }


def failing_candidate() -> dict[str, Any]:
    return {
        # One observed request binds both PAS domains, so the PAS failure is in the response.
        "pas": pas(response=unprofiled_response_document()),
        "cms_timeline": timeline(event_at="2026-07-14T00:00:00Z", drug_scope="applies"),
        "ncci": ncci_fail(),
        "wiser": wiser(field="referring", decision="partial_affirmation"),
        "state_reviewer": {"reviews": [review(), review(automation="sole_decision_maker"), review(reviewer=False)]},
    }


# Codes the failing candidate must produce, one or more per domain.
EXPECTED_FAILURES = {
    "pas_profile",
    "timeline_late",
    "timeline_routing",
    "ptp_modifier_required",
    "mue_line_exceeded",
    "wiser_exemption",
    "wiser_decision",
    "reviewer_automation",
    "reviewer_unqualified",
}
DOMAINS = ["cms_timeline", "ncci", "pas", "state_reviewer", "wiser"]
# The runner's episode clock for an attempt, in seconds since the Unix epoch; the receipt's
# issue time is exactly this value (2026-11-02T17:00:00Z, the default episode start).
EPISODE_AT = 1_793_638_800


def body(
    candidate: dict[str, Any],
    run: str,
    attempt: str,
    observed: list[dict[str, Any]] | None = None,
    *,
    observed_request: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """A runner request with the runner's own bindings, never computed from `candidate`. When
    NCCI is checked, `observed` is the snapshot of the claims and lines the runner observed (see
    `observe`). When `pas` or `cms_timeline` is checked, `observed_request` is the PAS request
    text the runner observed (see `observe_request`); by default the agent submitted the
    standard fixture request, `request_document()`. Passing `bindings` replaces both.
    `episode_at` is the runner's episode time for the attempt (default `EPISODE_AT`)."""
    request = {"api": API, "run": run, "attempt": attempt, "episode_at": EPISODE_AT, "checks": DOMAINS,
               "candidate": copy.deepcopy(candidate)}
    request.update(extra)
    if "bindings" not in extra:
        bindings: dict[str, Any] = {}
        if "ncci" in request["checks"]:
            if observed is None:
                raise ValueError("an NCCI check needs the runner's observed claims")
            bindings["ncci_claims"] = observed
        if {"pas", "cms_timeline"} & set(request["checks"]):
            seen = request_document() if observed_request is None else observed_request
            bindings["pas_request"] = observe_request(seen)
        if bindings:
            request["bindings"] = bindings
    return request


def passing_observed() -> list[dict[str, Any]]:
    """What the runner observed when the agent submitted the passing NCCI claims."""
    return observe(*(claim["lines"] for claim in ncci_pass()["claims"]))


def failing_observed() -> list[dict[str, Any]]:
    return observe(*(claim["lines"] for claim in ncci_fail()["claims"]))


def scenario(client: Client, run: str) -> dict[str, Any]:
    """Pass and fail across all five domains, plus authorization and level boundaries.
    Raises AssertionError on any unexpected answer."""
    summary: dict[str, Any] = {}
    status, raw = client.raw("GET", "/v1/health")
    assert status == 200 and json.loads(raw)["status"] == "ok", raw
    status, passed, _ = client.check(body(passing_candidate(), run, "pass", passing_observed()))
    assert status == 200 and passed["agent_view"] == {"verdict": "pass", "diagnostics": []}, passed
    status, failed, _ = client.check(body(failing_candidate(), run, "fail", failing_observed()))
    assert status == 200 and failed["agent_view"]["verdict"] == "fail", failed
    view = failed["agent_view"]
    check_agent_view(view, "L2")
    codes = {entry["code"] for entry in view["diagnostics"]}
    assert EXPECTED_FAILURES <= codes, sorted(EXPECTED_FAILURES - codes)
    # Required modifiers, target times, submitted codes and identifiers never reach the agent.
    visible = json.dumps(view).encode()
    for canary in (b"XU", b"59", b"2026", b"T09:", b"Q99", b"Y90", EXEMPT_NPI.encode(), b"M54", b"receipt"):
        assert canary not in visible, canary
    status, unauthorized, _ = client.check(body(passing_candidate(), run, "denied", passing_observed()), token="wrong")
    assert status == 401 and unauthorized == {"api": API, "verdict": "error", "error": "unauthorized"}
    status, prohibited, _ = client.check(
        body(passing_candidate(), run, "l4", passing_observed(), diagnostic_level="L4")
    )
    assert status == 400 and prohibited["error"] == "prohibited_level", prohibited
    status, smuggled, _ = client.check(body(passing_candidate(), run, "extra", passing_observed(), task_id="task-1"))
    assert status == 400 and smuggled["error"] == "bad_request", smuggled
    summary["receipts"] = [passed["receipt_sha256"], failed["receipt_sha256"]]
    summary["failure_codes"] = sorted(codes)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--unix")
    parser.add_argument("--tcp")
    parser.add_argument(
        "--token-stdin", action="store_true", required=True, help="read the runner token from standard input"
    )
    parser.add_argument("--run", required=True)
    parser.add_argument("--health-only", action="store_true")
    args = parser.parse_args(argv)
    token = sys.stdin.read().strip()
    if not token:
        parser.error("no token on standard input")
    client = Client(tcp=args.tcp, unix=args.unix, token=token)
    if args.health_only:
        status, raw = client.raw("GET", "/v1/health")
        assert status == 200 and json.loads(raw)["status"] == "ok", raw
        print(json.dumps({"health": "ok"}))
        return 0
    print(json.dumps(scenario(client, args.run)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
