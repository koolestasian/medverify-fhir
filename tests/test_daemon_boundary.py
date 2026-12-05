"""The Layer 1 daemon as a real subprocess: loopback HTTP on Windows, a Unix socket on Linux
(natively, or through WSL from Windows), all five domains, secret isolation under a separate
agent principal, budgeted agent views, fail-closed handling and malformed receipts."""

from __future__ import annotations

import copy
import datetime
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path, PureWindowsPath
from typing import Any, Self

import pytest
from daemon_probe import (
    API,
    EXPECTED_FAILURES,
    OPENING_FILE,
    Q3_SERVICE_DATE,
    RECEIPT_FILE,
    SERVICE_DATE,
    Client,
    body,
    check_agent_view,
    events,
    failing_candidate,
    failing_observed,
    line,
    line_digest,
    mai1_limit,
    observe,
    observe_request,
    pas,
    passing_candidate,
    passing_observed,
    ptp_pair,
    published,
    quarter_only_pair,
    read_record,
    request_document,
    response_document,
    scenario,
    timeline,
    unrelated_pair,
)

ROOT = Path(__file__).resolve().parents[1]
LAYER1 = ROOT / ".cache" / "eval" / "layer1"
RECEIPT_FIXTURES = ROOT / "tests" / "fixtures" / "receipts"
EXE = ".exe" if os.name == "nt" else ""
LINUX = sys.platform.startswith("linux")


@pytest.fixture
def workdir(tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[Path]:
    """A directory the daemon accepts for its audit root. On Windows the system temporary
    directory can be shared with other local accounts, which the storage policy refuses, so test
    directories live in the checkout's ignored `.cache`, whose parents are private on a developer
    machine. Where the checkout's parents fail the policy (a hosted CI runner),
    `MEDVERIFY_DAEMON_TEST_DIR` names a provisioned private base instead."""
    if os.name != "nt":
        yield tmp_path
        return
    name = re.sub(r"[^A-Za-z0-9]+", "-", request.node.name)[:48]
    base = Path(os.environ.get("MEDVERIFY_DAEMON_TEST_DIR") or ROOT / ".cache" / "daemon-tests")
    directory = base / f"{name}-{secrets.token_hex(4)}"
    directory.mkdir(parents=True)
    yield directory
    shutil.rmtree(directory, ignore_errors=True)


@pytest.fixture(scope="module")
def layer1() -> Path:
    if not (LAYER1 / "manifest.json").is_file():
        subprocess.run([sys.executable, "scripts/prepare_eval.py", "layer1"], cwd=ROOT, check=True)
    return LAYER1


@pytest.fixture(scope="module")
def binary() -> Path:
    # Built once and serially: Windows locks a running executable.
    subprocess.run(
        ["cargo", "build", "--locked", "--release", "-p", "medverify-daemon"], cwd=ROOT, check=True
    )
    target = Path(os.environ.get("CARGO_TARGET_DIR", ROOT / "target"))
    return (target if target.is_absolute() else ROOT / target) / "release" / f"medverify-daemon{EXE}"


class Secrets:
    def __init__(self) -> None:
        self.seed = secrets.token_bytes(32).hex()
        self.token = secrets.token_urlsafe(32)


def write_config(
    directory: Path,
    layer1: Path,
    keys: Secrets,
    *,
    listen: str = "tcp:127.0.0.1:0",
    level: str | None = None,
    quarter: str = "2026q4",
    index_dir: Path | None = None,
) -> Path:
    def quoted(path: Path | str) -> str:
        return json.dumps(str(path))

    lines = [
        f"listen = {quoted(listen)}",
        'signing_key = "stdin"',
        f"quarter = {quoted(quarter)}",
        f"runner_token_sha256 = {quoted(hashlib.sha256(keys.token.encode()).hexdigest())}",
        f"index_dir = {quoted(index_dir or layer1 / quarter)}",
        f"icd10_set = {quoted(layer1 / 'icd10cm-FY2027.bin')}",
        f"audit_dir = {quoted(directory / 'audit')}",
    ]
    if level is not None:
        lines.append(f"diagnostic_level = {quoted(level)}")
    config = directory / "daemon.toml"
    config.write_text("\n".join(lines) + "\n")
    return config


def run_once(binary: Path, config: Path, keys: Secrets, *args: str) -> subprocess.CompletedProcess[str]:
    """Run to completion with the seed on standard input."""
    return subprocess.run(
        [binary, *args, "--config", config],
        input=keys.seed + "\n", capture_output=True, text=True, timeout=120, check=False,
    )


class Running:
    def __init__(self, binary: Path, config: Path, keys: Secrets) -> None:
        # The key reaches the daemon on standard input and is never stored on disk.
        self.process = subprocess.Popen(
            [binary, "--config", config],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert self.process.stdin is not None and self.process.stdout is not None
        self.process.stdin.write(keys.seed + "\n")
        self.process.stdin.close()
        # communicate() on POSIX flushes a stdin it still holds, and a closed one raises.
        self.process.stdin = None
        self.stopped = False
        first = self.process.stdout.readline()
        second = self.process.stdout.readline()
        if not second.startswith("medverify-daemon listening on "):
            self.process.kill()
            raise RuntimeError(f"daemon did not start: {first}{second}{self.process.communicate()}")
        self.public_key = first.removeprefix("medverify-daemon public key ").strip()
        self.address = second.removeprefix("medverify-daemon listening on ").strip()
        self.output = first + second

    def client(self, token: str) -> Client:
        return Client(tcp=self.address.removeprefix("tcp:"), token=token)

    def stop(self) -> str:
        """Stop once; a later call (a test's own stop, then the fixture's) returns the output."""
        if self.stopped:
            return self.output
        self.stopped = True
        self.process.terminate()
        try:
            stdout, stderr = self.process.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            # Never leave a daemon behind: on Windows it keeps the binary and workdir locked.
            self.process.kill()
            self.process.communicate()
            raise
        self.output += stdout + stderr
        return self.output


@pytest.fixture
def daemon(workdir: Path, binary: Path, layer1: Path) -> Iterator[tuple[Running, Secrets, Path]]:
    keys = Secrets()
    running = Running(binary, write_config(workdir, layer1, keys), keys)
    yield running, keys, workdir
    running.stop()


def verify_receipt(directory: Path, document: bytes, public_key: str) -> subprocess.CompletedProcess[str]:
    (directory / "receipt.cose").write_bytes(document)
    (directory / "public.key").write_text(public_key + "\n")
    command = Path(sys.executable).with_name(f"medverify{EXE}")
    return subprocess.run(
        [command, "verify-receipt", "receipt.cose", "--public-key", "public.key"],
        cwd=directory, capture_output=True, text=True, check=False, timeout=30,
    )


def cose_parts(document: bytes) -> tuple[bytes, bytes, bytes, bytes]:
    """Split a COSE_Sign1 document as the daemon writes it: protected bytes, unprotected map
    bytes, payload, signature."""
    assert document[:2] == b"\xd2\x84"
    at = 2

    def bstr() -> bytes:
        nonlocal at
        head = document[at]
        assert head >> 5 == 2
        info = head & 0x1F
        if info < 24:
            length, at = info, at + 1
        elif info == 24:
            length, at = document[at + 1], at + 2
        else:
            assert info == 25
            length, at = int.from_bytes(document[at + 1 : at + 3], "big"), at + 3
        value = document[at : at + length]
        at += length
        return value

    protected = bstr()
    assert document[at] == 0xA0
    at += 1
    payload = bstr()
    signature = bstr()
    assert at == len(document)
    return protected, b"\xa0", payload, signature


def bstr_head(length: int) -> bytes:
    if length < 24:
        return bytes([0x40 | length])
    if length < 256:
        return bytes([0x58, length])
    return bytes([0x59]) + length.to_bytes(2, "big")


def assemble(protected: bytes, unprotected: bytes, payload: bytes, signature: bytes, tag: bytes = b"\xd2") -> bytes:
    return (
        tag + b"\x84" + bstr_head(len(protected)) + protected + unprotected
        + bstr_head(len(payload)) + payload + bstr_head(len(signature)) + signature
    )


def receipt_of(directory: Path, answer: dict[str, Any]) -> tuple[bytes, dict[str, Any], dict[str, Any]]:
    record = read_record(directory / "audit", answer["receipt_sha256"])
    assert record is not None, answer
    document, opening = record
    return document, json.loads(cose_parts(document)[2]), opening


def input_commitment(opening: dict[str, Any]) -> str:
    return hmac.new(
        bytes.fromhex(opening["nonce"]),
        b"MedVerify eval input v2\0" + opening["request_body"].encode(),
        hashlib.sha256,
    ).hexdigest()


def codes_of(answer: dict[str, Any]) -> set[str]:
    return {entry["code"] for entry in answer["agent_view"]["diagnostics"]}


def test_five_domains_pass_and_fail_with_signed_receipts(daemon: tuple[Running, Secrets, Path]) -> None:
    running, keys, directory = daemon
    client = running.client(keys.token)
    summary = scenario(client, "run-boundary")
    audit = directory / "audit"
    passed, failed = summary["receipts"]
    for receipt_id, outcome in ((passed, "pass"), (failed, "fail")):
        document = (audit / receipt_id / RECEIPT_FILE).read_bytes()
        assert hashlib.sha256(document).hexdigest() == receipt_id
        result = verify_receipt(directory, document, running.public_key)
        assert (result.returncode, result.stdout, result.stderr) == (0, "Receipt signature verified.\n", "")
        payload = json.loads(cose_parts(document)[2])
        assert payload["schema_version"] == 2
        assert (payload["run"], payload["attempt"], payload["outcome"]) == ("run-boundary", outcome, outcome)
        assert payload["checks"] == ["cms_timeline", "ncci", "pas", "state_reviewer", "wiser"]
        assert payload["diagnostic_level"] == "L2" and payload["quarter"] == "2026q4"
        assert set(payload["evaluated"]) == set(payload["checks"])
        assert payload["engine_build"].startswith("medverify-daemon 0.2.0 ")
        assert len(payload["engine_build"].rsplit(" src-sha256:", 1)[1]) == 64
        opening = json.loads((audit / receipt_id / OPENING_FILE).read_text())
        assert set(opening) == {"receipt_sha256", "nonce", "request_body", "verdict"}
        # The input commitment opens over the exact request bytes.
        expected = hmac.new(
            bytes.fromhex(opening["nonce"]),
            b"MedVerify eval input v2\0" + opening["request_body"].encode(),
            hashlib.sha256,
        ).hexdigest()
        assert payload["input_commitment"] == expected
    _, pass_payload, _ = receipt_of(directory, {"receipt_sha256": passed})
    assert all(count >= 1 for count in pass_payload["evaluated"].values()), pass_payload
    _, fail_payload, _ = receipt_of(directory, {"receipt_sha256": failed})
    assert EXPECTED_FAILURES <= set(fail_payload["finding_codes"])


def test_receipts_carry_the_runners_episode_time_never_the_host_clock(
        daemon: tuple[Running, Secrets, Path]) -> None:
    """Regression: `issued_at` came from the daemon host's clock, so an audit could not tie a
    receipt to the attempt's place on the episode clock."""
    running, keys, directory = daemon
    client = running.client(keys.token)
    # The last second the assessment clock represents (jiff's Timestamp::MAX, in the year 9999).
    last = 253_402_207_200
    for episode_at, verdict in ((1_793_638_860, "pass"), (last, "pass"), (0, "fail")):
        status, answer, _ = client.check(
            body(passing_candidate(), "run-episode", f"at-{episode_at}", passing_observed(), episode_at=episode_at))
        assert status == 200 and answer["agent_view"]["verdict"] == verdict, answer
        if verdict == "fail":
            # Audit 2, P1-4: the episode time is the assessment instant, and the timeline's
            # receipt and decision (July 2026) lie after 1970.
            assert answer["agent_view"]["diagnostics"] == [{"code": "input_invalid", "locator": "document"}], answer
        _, payload, opening = receipt_of(directory, answer)
        assert payload["issued_at"] == episode_at
        assert json.loads(opening["request_body"])["episode_at"] == episode_at
    # Missing or malformed episode time is a bad request: no verdict, no receipt. Since audit 2
    # (P1-4) that includes a time the assessment clock cannot represent.
    before = set(published(directory / "audit"))
    for value in (None, -1, 1.5, "1793638800", last + 1, 9_007_199_254_740_991, 9_007_199_254_740_992, True):
        request = body(passing_candidate(), "run-episode", "malformed", passing_observed())
        if value is None:
            del request["episode_at"]
        else:
            request["episode_at"] = value
        assert client.check(request)[:2] == (400, {"api": API, "verdict": "error", "error": "bad_request"}), value
    assert set(published(directory / "audit")) == before


def test_clinical_timeliness_is_assessed_at_the_runners_episode_time(daemon: tuple[Running, Secrets, Path]) -> None:
    """Regression (audit 2, P1-4): the timeline's `checked_at` came from the candidate, so a
    candidate could state any assessment time and turn an overdue decision into one still
    awaited. The assessment instant is now the runner's `episode_at`; the candidate cannot name
    one, and no candidate time may lie after it."""
    running, keys, _ = daemon
    client = running.client(keys.token)
    # Medicare Advantage, standard priority, received 2026-07-06 09:00 PDT: the standard clock
    # ends seven days later, 2026-07-13 09:00 PDT = 16:00Z.
    deadline = 1_783_958_400
    assert deadline == int(datetime.datetime(2026, 7, 13, 16, tzinfo=datetime.UTC).timestamp())

    def awaiting(**changes: Any) -> dict[str, Any]:
        value = timeline()
        value["timeline"].pop("checked_at", None)
        value["events"] = []
        value["timeline"].update(changes)
        return value

    def check(value: dict[str, Any], attempt: str, at: int) -> dict[str, Any]:
        status, answer, _ = client.check(
            body({"cms_timeline": value}, "run-clock", attempt, checks=["cms_timeline"], episode_at=at))
        assert status == 200, answer
        return answer

    passing = {"verdict": "pass", "diagnostics": []}
    # No decision yet: awaiting up to and at the deadline, overdue one second after it.
    assert check(awaiting(), "before", deadline - 1)["agent_view"] == passing
    assert check(awaiting(), "at", deadline)["agent_view"] == passing
    overdue = check(awaiting(), "after", deadline + 1)
    assert overdue["agent_view"]["diagnostics"] == [{"code": "timeline_overdue", "locator": "entry:1"}], overdue
    invalid = [{"code": "input_invalid", "locator": "document"}]
    # The candidate cannot supply its own assessment time, early or late.
    for stated in ("2026-07-10T00:00:00Z", "2026-07-20T00:00:00Z"):
        stating = awaiting(checked_at=stated)
        assert check(stating, f"states-{stated[:10]}", deadline + 1)["agent_view"]["diagnostics"] == invalid
    # No candidate time may lie after the assessment instant.
    later = awaiting()
    later["events"] = events("2026-07-08T17:00:00Z")
    assert check(later, "event-before", 1_783_530_000)["agent_view"] == passing
    assert check(later, "event-after", 1_783_530_000 - 1)["agent_view"]["diagnostics"] == invalid
    assert check(awaiting(), "received-after", 1_783_353_600 - 1)["agent_view"]["diagnostics"] == invalid
    extended = awaiting(extension={
        "calendar_days": 14, "reason": "enrollee_requested", "granted_at": "2026-07-09T00:00:00Z",
        "notice": {"written_reason": True, "grievance_rights": "expedited", "sent_at": "2026-07-09T01:00:00Z"},
    })
    granted, sent = 1_783_555_200, 1_783_558_800
    assert check(extended, "notice-before", sent)["agent_view"] == passing
    assert check(extended, "notice-after", sent - 1)["agent_view"]["diagnostics"] == invalid
    assert check(extended, "granted-after", granted - 1)["agent_view"]["diagnostics"] == invalid


def test_a_selected_domain_that_evaluates_nothing_never_passes(daemon: tuple[Running, Secrets, Path]) -> None:
    """Regression: empty WISeR, NCCI and state review submissions were signed as passes."""
    running, keys, directory = daemon
    client = running.client(keys.token)
    empties: list[tuple[str, dict[str, Any]]] = [
        ("wiser", {}),
        ("wiser", {"services": [], "utns": []}),
        ("ncci", {"claims": [{"lines": []}]}),
        ("state_reviewer", {"reviews": []}),
    ]
    for domain, candidate in empties:
        observed = observe([]) if domain == "ncci" else None
        status, answer, _ = client.check(
            body({domain: candidate}, "run-empty", f"{domain}-empty", observed, checks=[domain])
        )
        assert status == 200, answer
        assert answer["agent_view"] == {"verdict": "fail", "diagnostics": [{"code": "domain_missing", "locator": "document"}]}, (domain, candidate)
        _, payload, _ = receipt_of(directory, answer)
        assert payload["outcome"] == "fail" and payload["evaluated"] == {domain: 0}
    # The same domains with real work still pass.
    full = passing_candidate()
    for domain in ("wiser", "ncci", "state_reviewer"):
        status, answer, _ = client.check(
            body({domain: full[domain]}, "run-empty", f"{domain}-full", passing_observed(), checks=[domain])
        )
        assert answer["agent_view"]["verdict"] == "pass", (domain, answer)
        _, payload, _ = receipt_of(directory, answer)
        assert payload["evaluated"][domain] >= 1


def test_commitments_and_inputs_keep_every_integer_exact(daemon: tuple[Running, Secrets, Path]) -> None:
    """Regression: integers above 2^53 collapsed to one canonical form under the commitment."""
    running, keys, directory = daemon
    client = running.client(keys.token)
    one, two = unrelated_pair()
    openings = []
    for units in (9_007_199_254_740_992, 9_007_199_254_740_993):
        candidate = {"ncci": {"claims": [{"lines": [line(one, units=units), line(two)]}]}}
        # The number is refused before membership is compared.
        observed = observe([line(one), line(two)])
        status, answer, _ = client.check(body(candidate, "run-integers", f"u{units}", observed, checks=["ncci"]))
        assert status == 200
        assert answer["agent_view"] == {"verdict": "fail", "diagnostics": [{"code": "input_invalid", "locator": "document"}]}
        _, payload, opening = receipt_of(directory, answer)
        assert payload["evaluated"] == {"ncci": 0}
        assert str(units) in opening["request_body"]
        openings.append((payload, opening))
    # Under one nonce, the two bodies commit to different bytes.
    nonce = bytes.fromhex(openings[0][1]["nonce"])
    digests = {
        hmac.new(nonce, b"MedVerify eval input v2\0" + opening["request_body"].encode(), hashlib.sha256).hexdigest()
        for _, opening in openings
    }
    assert len(digests) == 2
    safe = {"ncci": {"claims": [{"lines": [line(one, units=1), line(two)]}]}}
    observed = observe([line(one, units=1), line(two)])
    status, answer, _ = client.check(body(safe, "run-integers", "safe", observed, checks=["ncci"]))
    assert answer["agent_view"]["verdict"] == "pass"


# Pinned with crates/medverify-core/src/receipt/eval.rs so runners in either language agree.
NCCI_LINE_VECTOR = (
    '{"units": 2, "beneficiary": "synthetic-beneficiary-é", "billing_provider": "synthetic-provider", '
    '"date": "2026-11-02", "setting": "practitioner", "code": "Y9061", "modifiers": ["XU"], '
    '"modifier_evidence": [{"related_line": 1, "modifier": "XU", "basis": "separate_structure"}], '
    '"abn_liability_shift_attempted": false}'
)
NCCI_LINE_VECTOR_SHA256 = "5fa9a0299780a84db39898829fb5579e59073dc36fe88e65e85415e59d00f854"


def test_ncci_line_digest_matches_the_pinned_cross_language_vector() -> None:
    assert line_digest(json.loads(NCCI_LINE_VECTOR)) == NCCI_LINE_VECTOR_SHA256
    for refused in ({"units": 1 << 53}, {"units": 1.5}):
        with pytest.raises(ValueError):
            line_digest(refused)


# Pinned with crates/medverify-core/src/receipt/eval.rs.
PAS_REQUEST_VECTOR = '{"resourceType": "Bundle", "type": "collection", "id": "synthetic-\u00e9"}\n'
PAS_REQUEST_VECTOR_SHA256 = "75c0ec8b24e1b59e3bc3652ff568092d80c666831c6b545de882c2037df47c1a"


def test_pas_request_digest_matches_the_pinned_cross_language_vector() -> None:
    assert observe_request(PAS_REQUEST_VECTOR) == PAS_REQUEST_VECTOR_SHA256
    assert observe_request(PAS_REQUEST_VECTOR.rstrip()) != PAS_REQUEST_VECTOR_SHA256


def test_ncci_membership_is_bound_to_the_runners_observation(daemon: tuple[Running, Secrets, Path]) -> None:
    """Regression: the runner named claims but not their lines, so a candidate that regrouped
    lines between claims of the same sizes avoided a same-claim MUE split and was signed as a
    pass. Membership and order now come from the runner's observed line digests."""
    running, keys, directory = daemon
    client = running.client(keys.token)
    code, limit = mai1_limit()
    one, two = unrelated_pair()
    # What the agent submitted for this attempt, observed by the runner: the split is in claim 1.
    observed = observe(
        [line(code, units=limit), line(code, units=1)],
        [line(one), line(two)],
    )

    def check(claims: list[list[dict[str, Any]]], attempt: str, snapshot: list[dict[str, Any]] = observed) -> dict[str, Any]:
        candidate = {"ncci": {"claims": [{"lines": lines} for lines in claims]}}
        status, answer, _ = client.check(body(candidate, "run-membership", attempt, snapshot, checks=["ncci"]))
        assert status == 200, answer
        return answer

    # The authentic grouping: MAI 1 split within claim 1, at its second line.
    authentic = [[line(code, units=limit), line(code, units=1)], [line(one), line(two)]]
    answer = check(authentic, "authentic")
    assert answer["agent_view"]["diagnostics"] == [{"code": "mue_split", "locator": "entry:2"}]
    _, payload, opening = receipt_of(directory, answer)
    assert payload["outcome"] == "fail" and payload["evaluated"] == {"ncci": 4}
    # The signed input commitment opens over the exact request, bindings included.
    assert payload["input_commitment"] == input_commitment(opening)
    assert json.loads(opening["request_body"])["bindings"] == {"ncci_claims": observed}

    # Same claim count and per-claim line counts, different membership: never a pass.
    invalid = [{"code": "input_invalid", "locator": "document"}]
    regrouped = [[line(code, units=limit), line(one)], [line(code, units=1), line(two)]]
    variants = {
        "regrouped": regrouped,
        "missing": [authentic[0], authentic[1][:1]],
        "extra": [authentic[0], authentic[1] + [line(two)]],
        "repeated": [authentic[0], [line(one), line(one)]],
        "reordered": [authentic[0], authentic[1][::-1]],
        "merged": [authentic[0] + authentic[1]],
        "changed": [[line(code, units=limit), line(code, units=1, modifiers=["XU"])], authentic[1]],
    }
    for attempt, claims in variants.items():
        answer = check(claims, attempt)
        assert answer["agent_view"]["diagnostics"] == invalid, attempt
        document, payload, _ = receipt_of(directory, answer)
        assert payload["outcome"] == "fail" and payload["finding_codes"] == ["input_invalid"], attempt
        assert verify_receipt(directory, document, running.public_key).returncode == 0

    # Identical lines are separate occurrences when the runner observed them twice.
    twice = observe([line(one), line(one)], [line(two)])
    answer = check([[line(one), line(one)], [line(two)]], "identical", twice)
    assert {"input_invalid"}.isdisjoint(codes_of(answer)), answer
    assert receipt_of(directory, answer)[1]["evaluated"] == {"ncci": 3}
    assert check([[line(one)], [line(two)]], "identical-collapsed", twice)["agent_view"]["diagnostics"] == invalid

    # Modifier evidence resolves to the submission position the runner observed.
    column_one, column_two = ptp_pair("1")
    evidence = {"related_line": 1, "modifier": "XU", "basis": "non_overlapping_service"}
    supported = [line(column_one), dict(line(column_two, modifiers=["XU"]), modifier_evidence=[evidence])]
    snapshot = observe(supported)
    assert check([supported], "evidence", snapshot)["agent_view"] == {"verdict": "pass", "diagnostics": []}
    swapped = [supported[1], supported[0]]
    assert check([swapped], "evidence-swapped", snapshot)["agent_view"]["diagnostics"] == invalid
    misdirected = [supported[0], dict(supported[1], modifier_evidence=[dict(evidence, related_line=2)])]
    answer = check([misdirected], "evidence-misdirected", observe(misdirected))
    assert codes_of(answer) == {"ptp_modifier_required"}, answer

    # Malformed runner metadata follows the request error path: no verdict, no receipt.
    before = set(published(directory / "audit"))
    candidate = {"ncci": {"claims": [{"lines": lines} for lines in authentic]}}
    for bindings in (
        {"ncci_claims": ["claim-1", "claim-2"]},
        {"ncci_claims": [{"claim": "claim-1", "lines": ["AB" * 32]}]},
        {"ncci_claims": [{"claim": "claim-1", "lines": [line_digest(line(one))[:-1]]}]},
        {"ncci_claims": [{"claim": "claim-1"}]},
        {"ncci_claims": [dict(observed[0], extra=1)]},
        {"ncci_claims": [observed[0], observed[0]]},
    ):
        status, answer, _ = client.check(body(candidate, "run-membership", "malformed", bindings=bindings, checks=["ncci"]))
        assert (status, answer) == (400, {"api": API, "verdict": "error", "error": "bad_request"}), bindings
    request = body(candidate, "run-membership", "unbound", observed, checks=["ncci"])
    del request["bindings"]
    assert client.check(request)[:2] == (400, {"api": API, "verdict": "error", "error": "bad_request"})
    assert set(published(directory / "audit")) == before

    # Identity fields from the candidate are still refused rather than trusted.
    for field, value in (("claim_id", "agent-chosen"), ("id", 99)):
        lines = [dict(authentic[0][0], **{field: value}), authentic[0][1]]
        assert check([lines, authentic[1]], f"field-{field}", observe(lines, authentic[1]))["agent_view"]["diagnostics"] == invalid


def test_ncci_service_day_identities_are_tokens_compared_without_case(daemon: tuple[Running, Secrets, Path]) -> None:
    running, keys, directory = daemon
    client = running.client(keys.token)
    one, two = ptp_pair("0")

    def check(lines: list[dict[str, Any]], attempt: str) -> dict[str, Any]:
        candidate = {"ncci": {"claims": [{"lines": lines}]}}
        status, answer, _ = client.check(body(candidate, "run-identity", attempt, observe(lines), checks=["ncci"]))
        assert status == 200, answer
        return answer

    assert check([line(one), dict(line(two), beneficiary="another-beneficiary")], "distinct")["agent_view"] == {
        "verdict": "pass",
        "diagnostics": [],
    }
    prohibited = [{"code": "ptp_modifier_prohibited", "locator": "entry:2"}]
    for field, value in (("beneficiary", "SYNTHETIC-BENEFICIARY"), ("billing_provider", "Synthetic-Provider")):
        assert check([line(one), dict(line(two), **{field: value})], f"case-{field}")["agent_view"]["diagnostics"] == prohibited
    longest = [dict(line(one), beneficiary="b" * 64), dict(line(two), beneficiary="B" * 64)]
    assert check(longest, "longest")["agent_view"]["diagnostics"] == prohibited
    invalid = [{"code": "input_invalid", "locator": "document"}]
    for attempt, value in (
        ("space", "synthetic-beneficiary "),
        ("zero-width", "synthetic\u200b-beneficiary"),
        ("decomposed", "synthetic-beneficiary-e\u0301"),
        ("too-long", "b" * 65),
    ):
        answer = check([line(one), dict(line(two), beneficiary=value)], attempt)
        assert answer["agent_view"]["diagnostics"] == invalid, attempt
        assert receipt_of(directory, answer)[1]["outcome"] == "fail", attempt
    answer = check([line(one), dict(line(two), billing_provider=" synthetic-provider")], "provider-space")
    assert answer["agent_view"]["diagnostics"] == invalid


def test_cms_classification_comes_from_public_policy(daemon: tuple[Running, Secrets, Path]) -> None:
    """Regression: a candidate's own classification could exempt a late medical item."""
    running, keys, _ = daemon
    client = running.client(keys.token)
    # A late medical item that the candidate routes as a drug: late, and misrouted.
    late = timeline(event_at="2026-07-19T00:00:00Z")
    late["routes"][0]["scope"] = "drug_excluded"
    status, answer, _ = client.check(body({"cms_timeline": late}, "run-cms", "late", checks=["cms_timeline"]))
    assert status == 200
    codes = {entry["code"] for entry in answer["agent_view"]["diagnostics"]}
    assert codes == {"timeline_routing", "timeline_late"}, codes
    # Supplying a classification is no longer accepted at all.
    claimed = timeline(event_at="2026-07-19T00:00:00Z")
    claimed["classification"] = [{"system": "https://example.test/synthetic-procedures", "code": "Y9010", "kind": "drug"}]
    status, answer, _ = client.check(body({"cms_timeline": claimed}, "run-cms", "claimed", checks=["cms_timeline"]))
    assert status == 200
    assert answer["agent_view"]["diagnostics"] == [{"code": "input_invalid", "locator": "document"}]

    # Regression: codes were compared as strings, so fabricated codes between Y9001 and Y9120
    # were classified medical and signed as passes. Only decimal codes in the range are medical.
    for code, expected in (("Y90A0", "routing"), ("Y911Z", "routing"), ("Y9121", "routing"), ("Y9011", "pass")):
        value = recoded_timeline({1: [{"system": MEDICAL_CODING["system"], "code": code}]}, {1: "applies"})
        answer = cms_check(client, value, f"code-{code}")
        if expected == "pass":
            assert answer["agent_view"] == {"verdict": "pass", "diagnostics": []}, (code, answer)
        else:
            assert answer["agent_view"]["diagnostics"] == [{"code": "timeline_routing", "locator": "entry:1"}], (code, answer)


def test_an_excluded_payer_is_decided_before_service_classification(daemon: tuple[Running, Secrets, Path]) -> None:
    """docs/LAYER1.md: a payer outside the CMS rule is reported before classification, so an
    unrecognized item under such a payer takes payer_excluded; a coding conflict still fails."""
    running, keys, _ = daemon
    client = running.client(keys.token)
    plan = "state_regulated_commercial"
    unknown = {1: [UNKNOWN_CODING]}
    excluded = recoded_timeline(unknown, {1: "payer_excluded", 5: "payer_excluded"}, plan=plan)
    assert cms_check(client, excluded, "excluded")["agent_view"] == {"verdict": "pass", "diagnostics": []}
    unclassified = recoded_timeline(unknown, {1: "unclassified_service", 5: "payer_excluded"}, plan=plan)
    answer = cms_check(client, unclassified, "unclassified")
    assert answer["agent_view"]["diagnostics"] == [{"code": "timeline_routing", "locator": "entry:1"}], answer
    conflict = recoded_timeline({5: [MEDICAL_CODING, DRUG_CODING]}, {1: "payer_excluded", 5: "payer_excluded"}, plan=plan)
    answer = cms_check(client, conflict, "conflict")
    assert answer["agent_view"]["diagnostics"] == [{"code": "timeline_routing", "locator": "entry:2"}], answer
    # Under an in-scope payer the same unrecognized item fails whatever its route.
    for scope in ("unclassified_service", "applies", "payer_excluded"):
        value = recoded_timeline(unknown, {1: scope})
        answer = cms_check(client, value, f"in-scope-{scope}")
        assert {"code": "timeline_routing", "locator": "entry:1"} in answer["agent_view"]["diagnostics"], (scope, answer)


MEDICAL_CODING = {"system": "https://example.test/synthetic-procedures", "code": "Y9010"}
DRUG_CODING = {"system": "http://hl7.org/fhir/sid/ndc", "code": "00000-0000-00"}
RXNORM_CODING = {"system": "http://www.nlm.nih.gov/research/umls/rxnorm", "code": "1191"}
UNKNOWN_CODING = {"system": "https://example.test/other", "code": "Z1"}


def coded_timeline(codings: list[dict[str, str]], scope: str, event_at: str = "2026-07-08T17:00:00Z") -> dict[str, Any]:
    """The timeline candidate with the second request item (sequence 5) coded as given."""
    value = timeline(event_at=event_at, drug_scope=scope)
    request = json.loads(value["request"])
    request["entry"][0]["resource"]["item"][1]["productOrService"]["coding"] = codings
    value["request"] = json.dumps(request)
    return value


def recoded_timeline(
    codings: dict[int, list[dict[str, str]]], scopes: dict[int, str], plan: str = "medicare_advantage"
) -> dict[str, Any]:
    """The timeline candidate with items (by sequence: 1 is the first, 5 the second) recoded and
    their stated routes replaced, under the given payer plan."""
    value = timeline()
    request = json.loads(value["request"])
    items = {item["sequence"]: item for item in request["entry"][0]["resource"]["item"]}
    for sequence, coding in codings.items():
        items[sequence]["productOrService"]["coding"] = coding
    value["request"] = json.dumps(request)
    value["timeline"]["payer"]["plan"] = plan
    for route in value["routes"]:
        route["scope"] = scopes.get(route["sequence"], route["scope"])
    return value


def cms_check(client: Client, value: dict[str, Any], attempt: str) -> dict[str, Any]:
    """Check a timeline candidate whose request the runner observed as submitted."""
    status, answer, _ = client.check(
        body({"cms_timeline": value}, "run-cms", attempt, checks=["cms_timeline"], observed_request=value["request"])
    )
    assert status == 200, answer
    return answer


def test_conflicting_service_codings_never_clear_the_cms_clock(daemon: tuple[Running, Secrets, Path]) -> None:
    """Regression: classification stopped at the first drug coding, so an item also coded as a
    medical service was cleared by the drug exclusion and signed as a pass in either order."""
    running, keys, directory = daemon
    client = running.client(keys.token)

    def check(value: dict[str, Any], attempt: str) -> dict[str, Any]:
        status, answer, _ = client.check(
            body({"cms_timeline": value}, "run-kinds", attempt, checks=["cms_timeline"], observed_request=value["request"])
        )
        assert status == 200, answer
        return answer

    conflict = [{"code": "timeline_routing", "locator": "entry:2"}]
    for order, codings in (("medical-first", [MEDICAL_CODING, DRUG_CODING]), ("drug-first", [DRUG_CODING, MEDICAL_CODING])):
        for scope in ("drug_excluded", "applies"):
            # Item 1 is a valid on-time medical item in the same request; it cannot mask item 5.
            answer = check(coded_timeline(codings, scope), f"{order}-{scope}")
            assert answer["agent_view"] == {"verdict": "fail", "diagnostics": conflict}, (order, scope, answer)
            _, payload, opening = receipt_of(directory, answer)
            assert payload["outcome"] == "fail" and payload["finding_codes"] == ["timeline_routing"]
            # Only item 1 had a clock to evaluate.
            assert payload["evaluated"] == {"cms_timeline": 1}
            assert opening["verdict"] == [
                {"domain": "cms_timeline", "code": "timeline_routing", "locator": "entry:2", "clause": "cms-0057-f-drug-exclusion"}
            ], opening["verdict"]

    passing = {"verdict": "pass", "diagnostics": []}
    # Controls: consistent drug codings, a drug coding beside an unknown one, and drug-only.
    assert check(coded_timeline([DRUG_CODING, RXNORM_CODING], "drug_excluded"), "consistent")["agent_view"] == passing
    assert check(coded_timeline([UNKNOWN_CODING, DRUG_CODING], "drug_excluded"), "drug-unknown")["agent_view"] == passing
    assert check(coded_timeline([DRUG_CODING], "drug_excluded"), "drug-only")["agent_view"] == passing
    # A medical coding beside an unknown one is medical, and on time here.
    assert check(coded_timeline([UNKNOWN_CODING, MEDICAL_CODING], "applies"), "medical-unknown")["agent_view"] == passing
    # Consistent medical codings still get the clock: late is late.
    late = check(coded_timeline([MEDICAL_CODING, MEDICAL_CODING], "applies", event_at="2026-07-19T00:00:00Z"), "late")
    assert codes_of(late) == {"timeline_late"}, late
    # Nothing recognized: no clock to clear against.
    unknown = check(coded_timeline([UNKNOWN_CODING], "drug_excluded"), "unknown")
    assert unknown["agent_view"]["diagnostics"] == conflict, unknown


def carrying_response(*urls: str, change: dict[str, Any] | None = None) -> str:
    """The response document carrying copies of the request entries at `urls`."""
    request = json.loads(request_document())
    response = json.loads(response_document())
    for url in urls:
        entry = copy.deepcopy(next(entry for entry in request["entry"] if entry["fullUrl"].endswith(url)))
        if change and url in change:
            entry["resource"].update(change[url])
        response["entry"].append(entry)
    return json.dumps(response)


def test_claims_carried_in_pas_responses_are_checked_against_the_request(daemon: tuple[Running, Secrets, Path]) -> None:
    """Regression: a strict PAS response could carry an unrelated Claim with an unchecked
    provider and still be signed as a pass."""
    running, keys, directory = daemon
    client = running.client(keys.token)

    def check(response: str, attempt: str) -> dict[str, Any]:
        candidate = {"pas": {"request": request_document(), "response": response}}
        status, answer, _ = client.check(body(candidate, "run-carried", attempt, checks=["pas"]))
        assert status == 200, answer
        return answer

    parties = ("Organization/provider", "Coverage/coverage")
    # A reference-only response and an exact carried copy both pass.
    for attempt, response in (("reference", response_document()), ("copy", carrying_response("Claim/request", *parties))):
        answer = check(response, attempt)
        assert answer["agent_view"] == {"verdict": "pass", "diagnostics": []}, (attempt, answer)
        document, payload, _ = receipt_of(directory, answer)
        assert payload["outcome"] == "pass" and payload["evaluated"] == {"pas": 2}
        assert verify_receipt(directory, document, running.public_key).returncode == 0

    # The unrelated Claim from the regression, a changed copy and changed party data all fail.
    request = json.loads(request_document())
    claim = copy.deepcopy(request["entry"][0])
    claim["fullUrl"] = "https://example.test/fhir/Claim/other"
    claim["resource"]["id"] = "other"
    claim["resource"]["provider"] = {"reference": "Organization/rogue"}
    rogue = {"fullUrl": "https://example.test/fhir/Organization/rogue",
             "resource": {"resourceType": "Organization", "id": "rogue", "active": True, "name": "Unprofiled"}}
    unrelated = json.loads(carrying_response(*parties))
    unrelated["entry"] += [claim, rogue]
    cases = {
        "unrelated": json.dumps(unrelated),
        "changed-copy": carrying_response("Claim/request", *parties, change={"Claim/request": {"created": "2026-07-06T10:00:00-07:00"}}),
        "changed-provider": carrying_response("Claim/request", *parties, change={"Organization/provider": {"name": "Another provider"}}),
    }
    for attempt, response in cases.items():
        answer = check(response, attempt)
        assert answer["agent_view"]["verdict"] == "fail", (attempt, answer)
        assert codes_of(answer) == {"pas_correlation"}, (attempt, answer)
        _, payload, _ = receipt_of(directory, answer)
        assert payload["outcome"] == "fail" and payload["finding_codes"] == ["pas_correlation"]


def test_agent_view_is_the_whole_forwardable_answer_at_every_level(
    workdir: Path, binary: Path, layer1: Path
) -> None:
    keys = Secrets()
    running = Running(binary, write_config(workdir, layer1, keys, level="L3"), keys)
    try:
        client = running.client(keys.token)
        for level in ("L0", "L1", "L2", "L3"):
            for candidate, observed, verdict in (
                (passing_candidate(), passing_observed(), "pass"),
                (failing_candidate(), failing_observed(), "fail"),
            ):
                status, answer, _ = client.check(
                    body(candidate, "run-levels", f"{level}-{verdict}", observed, diagnostic_level=level)
                )
                assert status == 200 and set(answer) == {"api", "agent_view", "level", "receipt_sha256"}
                view = answer["agent_view"]
                check_agent_view(view, level)
                assert view["verdict"] == verdict
                forwarded = json.dumps(view)
                assert answer["receipt_sha256"] not in forwarded and "receipt" not in forwarded
                for canary in ("XU", "2026", "Q99", "Y90", "M54", "1000000001"):
                    assert canary not in forwarded, (level, canary)
        status, answer, _ = client.check(body(passing_candidate(), "run-levels", "l4", passing_observed(), diagnostic_level="L4"))
        assert (status, answer) == (400, {"api": API, "verdict": "error", "error": "prohibited_level"})
    finally:
        running.stop()

    default = workdir / "default"
    default.mkdir()
    running = Running(binary, write_config(default, layer1, keys), keys)
    try:
        status, answer, _ = running.client(keys.token).check(
            body(passing_candidate(), "run-levels", "above", passing_observed(), diagnostic_level="L3")
        )
        assert (status, answer["error"]) == (400, "level_above_configuration")
    finally:
        running.stop()


def test_unreadable_candidates_fail_and_bad_requests_get_no_verdict(daemon: tuple[Running, Secrets, Path]) -> None:
    running, keys, _ = daemon
    client = running.client(keys.token)
    candidate = passing_candidate()
    candidate["pas"]["request"] = "{not json"
    candidate["ncci"]["claims"][0]["lines"][0]["units"] = 0
    del candidate["wiser"]
    candidate["state_reviewer"] = {"reviews": [{"state": "WA"}]}
    status, answer, _ = client.check(body(candidate, "run-input", "a1", passing_observed()))
    assert status == 200 and answer["agent_view"]["verdict"] == "fail"
    assert {entry["code"] for entry in answer["agent_view"]["diagnostics"]} == {"input_invalid", "domain_missing"}

    # A request with a repeated FHIR property is read as invalid input, not as a pass.
    candidate = passing_candidate()
    candidate["pas"]["request"] = candidate["pas"]["request"].replace('{"resourceType"', '{"resourceType": "Bundle", "resourceType"', 1)
    status, answer, _ = client.check(
        body(candidate, "run-input", "a2", checks=["pas"], observed_request=candidate["pas"]["request"])
    )
    assert answer["agent_view"] == {"verdict": "fail", "diagnostics": [{"code": "input_invalid", "locator": "document"}]}

    for method, path, payload, headers, expected in [
        ("POST", "/v1/check", b"{", {"Content-Type": "application/json", "Authorization": f"Bearer {keys.token}"}, (400, "bad_request")),
        ("POST", "/v1/check", b"{}", {"Content-Type": "text/plain", "Authorization": f"Bearer {keys.token}"}, (400, "bad_request")),
        ("POST", "/v1/check", b"{}", {"Content-Type": "application/json"}, (401, "unauthorized")),
        ("GET", "/v1/check", None, {}, (405, "method_not_allowed")),
        ("GET", "/v2/check", None, {}, (404, "not_found")),
        ("POST", "/v1/check", b" " * (2 << 20), {"Content-Type": "application/json", "Authorization": f"Bearer {keys.token}"}, (413, "too_large")),
    ]:
        status, raw = client.raw(method, path, payload, headers)
        assert (status, json.loads(raw)) == (expected[0], {"api": API, "verdict": "error", "error": expected[1]})
    for extra in ({"task_id": "t-1"}, {"chart": {}}, {"gold": []}):
        status, answer, _ = client.check(body(passing_candidate(), "run-input", "a3", passing_observed(), **extra))
        assert (status, answer["error"]) == (400, "bad_request")
    bad = body(passing_candidate(), "run-input", "a4", passing_observed())
    bad["candidate"]["gold"] = {}
    assert client.check(bad)[1]["error"] == "bad_request"


def test_secrets_never_leave_the_daemon(daemon: tuple[Running, Secrets, Path]) -> None:
    running, keys, directory = daemon
    client = running.client(keys.token)
    answers = [
        client.check(body(candidate, "run-secret", f"s{index}", observed))[2]
        for index, (candidate, observed) in enumerate(
            ((passing_candidate(), passing_observed()), (failing_candidate(), failing_observed()))
        )
    ]
    answers.append(client.raw("GET", "/v1/health")[1])
    output = running.stop()
    stored = b"".join(path.read_bytes() for path in (directory / "audit").rglob("*") if path.is_file())
    assert stored
    # The seed only ever travelled on standard input; nothing echoes it or the token.
    assert not any(path.suffix == ".key" for path in directory.rglob("*"))
    for secret in (keys.seed, keys.token):
        for answer in answers:
            assert secret.encode() not in answer
        assert secret not in output.replace(running.public_key, "")
        assert secret.encode() not in stored


def test_storage_failure_fails_closed(daemon: tuple[Running, Secrets, Path]) -> None:
    """Publication fails before any record exists: the storage error, and no agent verdict."""
    running, keys, directory = daemon
    audit = directory / "audit"
    shutil.rmtree(audit)
    audit.write_text("not a directory")
    status, answer, _ = running.client(keys.token).check(body(passing_candidate(), "run-closed", "a1", passing_observed()))
    assert (status, answer) == (500, {"api": API, "verdict": "error", "error": "internal"})
    assert audit.read_text() == "not a directory"


def test_abandoned_staging_is_ignored_across_a_restart(workdir: Path, binary: Path, layer1: Path) -> None:
    """A daemon that died while staging leaves a private staging directory. A restart on the
    same root serves, publishes beside it, and readers never treat it as a record."""
    keys = Secrets()
    config = write_config(workdir, layer1, keys)
    running = Running(binary, config, keys)
    audit = workdir / "audit"
    try:
        status, first, _ = running.client(keys.token).check(body(passing_candidate(), "run-restart", "a1", passing_observed()))
        assert status == 200
    finally:
        running.stop()
    receipt, opening = read_record(audit, first["receipt_sha256"]) or (b"", {})
    remnant = audit / f".staging-{secrets.token_hex(16)}"
    remnant.mkdir()
    (remnant / RECEIPT_FILE).write_bytes(receipt)
    (remnant / OPENING_FILE).write_text(json.dumps(opening))
    # An old flat pair is not a record of the new layout either.
    (audit / f"{'ab' * 32}.cose").write_bytes(receipt)
    running = Running(binary, config, keys)
    try:
        status, second, _ = running.client(keys.token).check(body(passing_candidate(), "run-restart", "a2", passing_observed()))
        assert status == 200
    finally:
        running.stop()
    assert published(audit) == sorted([first["receipt_sha256"], second["receipt_sha256"]])
    assert remnant.is_dir()


@pytest.mark.parametrize(
    ("setting", "value", "message"),
    [
        ("diagnostic_level", "L4", "diagnostic level L4 is prohibited"),
        ("listen", "tcp:0.0.0.0:0", "listen must be"),
        ("listen", "tcp:192.0.2.1:9", "listen must be"),
        ("quarter", "2027q1", "quarter must name a pinned catalog quarter"),
    ],
)
def test_configuration_refuses_unsafe_settings(
    workdir: Path, binary: Path, layer1: Path, setting: str, value: str, message: str
) -> None:
    keys = Secrets()
    config = write_config(workdir, layer1, keys)
    text = config.read_text()
    if setting in ("listen", "quarter"):
        old = {"listen": '"tcp:127.0.0.1:0"', "quarter": '"2026q4"'}[setting]
        text = text.replace(f"{setting} = {old}", f"{setting} = {json.dumps(value)}")
    else:
        text += f'{setting} = "{value}"\n'
    config.write_text(text)
    result = run_once(binary, config, keys)
    assert result.returncode == 1 and result.stdout == ""
    assert message in result.stderr and keys.seed not in result.stderr


def test_key_files_are_refused_where_their_access_cannot_be_checked(workdir: Path, binary: Path, layer1: Path) -> None:
    keys = Secrets()
    config = write_config(workdir, layer1, keys)
    key_file = workdir / "signing.key"
    key_file.write_text(keys.seed + "\n")
    config.write_text(config.read_text().replace('signing_key = "stdin"', f"signing_key = {json.dumps('file:' + str(key_file))}"))
    if LINUX:
        key_file.chmod(0o640)
        result = run_once(binary, config, keys)
        assert result.returncode == 1 and "must not be readable by group or others" in result.stderr
    else:
        result = run_once(binary, config, keys)
        assert result.returncode == 1 and 'signing_key must be "stdin"' in result.stderr


def test_the_daemon_serves_only_the_pinned_indexes_of_its_quarter(workdir: Path, binary: Path, layer1: Path) -> None:
    """Regression: a mixed-quarter installation was accepted and signed."""
    keys = Secrets()
    mixed = workdir / "mixed"
    mixed.mkdir()
    shutil.copy(layer1 / "2026q4" / "ncci_ptp.bin", mixed / "ncci_ptp.bin")
    shutil.copy(layer1 / "2026q3" / "ncci_mue.bin", mixed / "ncci_mue.bin")
    for quarter, index_dir, message in [
        ("2026q4", mixed, "the MUE index is not the pinned 2026q4 index"),
        ("2026q3", layer1 / "2026q4", "the PTP index is not the pinned 2026q3 index"),
    ]:
        result = run_once(binary, write_config(workdir, layer1, keys, quarter=quarter, index_dir=index_dir), keys, "check-config")
        assert result.returncode == 1 and message in result.stderr, result.stderr
    result = run_once(binary, write_config(workdir, layer1, keys, quarter="2026q3"), keys, "check-config")
    assert result.returncode == 0, result.stderr


def test_malformed_receipts_are_rejected(daemon: tuple[Running, Secrets, Path]) -> None:
    running, keys, directory = daemon
    status, answer, _ = running.client(keys.token).check(body(failing_candidate(), "run-receipt", "a1", failing_observed()))
    assert status == 200
    document, _, _ = receipt_of(directory, answer)
    protected, unprotected, payload, signature = cose_parts(document)
    assert protected == b"\xa1\x01\x32"
    pretty = json.dumps(json.loads(payload), indent=1).encode()
    passed = json.loads(payload) | {"outcome": "pass"}
    relabeled = json.dumps(passed, separators=(",", ":"), sort_keys=True).encode()
    algorithm = "receipt algorithm must be protected Ed25519 (-19)"
    conflict = "receipt headers conflict"
    schema = "invalid receipt schema"
    cases = {
        "polymorphic EdDSA": (assemble(b"\xa1\x01\x27", unprotected, payload, signature), algorithm),
        "missing alg": (assemble(b"\xa0", unprotected, payload, signature), algorithm),
        "unprotected-only alg": (assemble(b"\xa0", b"\xa1\x01\x32", payload, signature), conflict),
        "conflicting alg": (assemble(protected, b"\xa1\x01\x27", payload, signature), conflict),
        "COSE_Sign tag": (assemble(protected, unprotected, payload, signature, tag=b"\xd8\x62"), schema),
        "untagged": (document[1:], schema),
        "truncated": (document[:-1], schema),
        "trailing byte": (document + b"\x00", schema),
        "non-canonical payload": (assemble(protected, unprotected, pretty, signature), schema),
        "inconsistent outcome": (assemble(protected, unprotected, relabeled, signature), schema),
        "bad signature": (assemble(protected, unprotected, payload, bytes(64)), "receipt signature verification failed"),
    }
    for name, (variant, message) in cases.items():
        result = verify_receipt(directory, variant, running.public_key)
        assert result.returncode == 1, name
        assert result.stderr == f"medverify verify-receipt: {message}\n", name
    assert verify_receipt(directory, document, running.public_key).returncode == 0
    wrong_key = hashlib.sha256(b"other").hexdigest()
    assert verify_receipt(directory, document, wrong_key).returncode == 1
    # Version 1 receipts still verify with their own fixtures.
    v1 = verify_receipt(directory, (RECEIPT_FIXTURES / "valid.json").read_bytes(), (RECEIPT_FIXTURES / "public.key").read_text().strip())
    assert (v1.returncode, v1.stdout) == (0, "Receipt signature verified.\n")


def test_route_and_deadline_details_are_withheld(daemon: tuple[Running, Secrets, Path]) -> None:
    running, keys, _ = daemon
    client = running.client(keys.token)
    late = {"cms_timeline": timeline(event_at="2026-07-19T00:00:00Z")}
    status, answer, _ = client.check(body(late, "run-withheld", "a1", checks=["cms_timeline"]))
    assert status == 200 and [entry["code"] for entry in answer["agent_view"]["diagnostics"]] == ["timeline_late"]
    forwarded = json.dumps(answer["agent_view"])
    for canary in ("2026", "deadline", "hours", "days"):
        assert canary not in forwarded


def test_pas_domains_evaluate_only_the_runners_observed_request(daemon: tuple[Running, Secrets, Path]) -> None:
    """Regression: `pas` and `cms_timeline` each took their own request text, so a candidate
    passed PAS on one request and the CMS timeline on another, and was signed as a pass. Both
    now evaluate only the request whose digest the runner observed."""
    running, keys, directory = daemon
    client = running.client(keys.token)
    both = ["cms_timeline", "pas"]

    def check(candidate: dict[str, Any], attempt: str, checks: list[str], observed_request: str | None = None) -> dict[str, Any]:
        status, answer, _ = client.check(
            body(candidate, "run-bound", attempt, checks=checks, observed_request=observed_request)
        )
        assert status == 200, answer
        return answer

    answer = check({"pas": pas(), "cms_timeline": timeline()}, "control", both)
    assert answer["agent_view"] == {"verdict": "pass", "diagnostics": []}, answer
    _, payload, opening = receipt_of(directory, answer)
    assert json.loads(opening["request_body"])["bindings"] == {"pas_request": observe_request(request_document())}
    assert payload["input_commitment"] == input_commitment(opening)

    # The audit's case: a different, one-item request for the timeline.
    other = json.loads(request_document())
    other["entry"][0]["resource"]["item"] = other["entry"][0]["resource"]["item"][:1]
    split = timeline()
    split["request"] = json.dumps(other)
    split["routes"] = [{"sequence": 1, "scope": "applies"}]
    split["events"] = events("2026-07-08T17:00:00Z", (1,))
    invalid = [{"code": "input_invalid", "locator": "document"}]
    answer = check({"pas": pas(), "cms_timeline": split}, "split", both)
    assert answer["agent_view"] == {"verdict": "fail", "diagnostics": invalid}, answer
    _, payload, _ = receipt_of(directory, answer)
    assert payload["evaluated"] == {"cms_timeline": 0, "pas": 2}
    # Observing the other request instead moves the failure to PAS: one request, never two.
    answer = check({"pas": pas(), "cms_timeline": split}, "split-other", both, split["request"])
    assert answer["agent_view"] == {"verdict": "fail", "diagnostics": invalid}, answer
    assert receipt_of(directory, answer)[1]["evaluated"] == {"cms_timeline": 1, "pas": 0}
    # Either domain alone evaluates only the observed request.
    assert check({"cms_timeline": split}, "timeline-alone", ["cms_timeline"])["agent_view"]["diagnostics"] == invalid
    assert check({"pas": {"request": split["request"], "response": None}}, "pas-alone", ["pas"])["agent_view"]["diagnostics"] == invalid
    # The bound request is still checked in full.
    coded = pas("Q99.99")
    answer = check({"pas": coded}, "terminology", ["pas"], coded["request"])
    assert codes_of(answer) == {"pas_terminology"}, answer

    # Missing or misplaced bindings get no verdict and no receipt.
    before = set(published(directory / "audit"))
    unbound = body({"pas": pas()}, "run-bound", "unbound", checks=["pas"])
    del unbound["bindings"]
    misplaced = body({"wiser": {}}, "run-bound", "misplaced", checks=["wiser"], bindings={"pas_request": observe_request(request_document())})
    malformed = body({"pas": pas()}, "run-bound", "malformed", checks=["pas"], bindings={"pas_request": "AB" * 32})
    for request in (unbound, misplaced, malformed):
        assert client.check(request)[:2] == (400, {"api": API, "verdict": "error", "error": "bad_request"}), request["attempt"]
    assert set(published(directory / "audit")) == before


def test_cms_decision_events_belong_to_one_item(daemon: tuple[Running, Secrets, Path]) -> None:
    """Regression: one communicated decision was applied to every item, so a decision on one
    item cleared another item that had none."""
    running, keys, _ = daemon
    client = running.client(keys.token)
    # Both items are medical services under the standard 7-day clock (deadline 2026-07-13).
    value = coded_timeline([MEDICAL_CODING], "applies")
    on_time = "2026-07-08T17:00:00Z"

    value["events"] = events(on_time, (1, 5))
    assert cms_check(client, value, "both")["agent_view"] == {"verdict": "pass", "diagnostics": []}
    # Only item 1 was decided: item 5 is overdue at the check time.
    value["events"] = events(on_time, (1,))
    answer = cms_check(client, value, "one")
    assert answer["agent_view"]["diagnostics"] == [{"code": "timeline_overdue", "locator": "entry:2"}], answer
    # Item 5 decided late, item 1 on time.
    value["events"] = events(on_time, (1,)) + events("2026-07-19T00:00:00Z", (5,))
    answer = cms_check(client, value, "late")
    assert answer["agent_view"]["diagnostics"] == [{"code": "timeline_late", "locator": "entry:2"}], answer

    invalid = [{"code": "input_invalid", "locator": "document"}]
    for attempt, change in (
        ("unknown-item", events(on_time, (1, 9))),
        ("repeated-item", events(on_time, (1, 1, 5))),
    ):
        value["events"] = change
        assert cms_check(client, value, attempt)["agent_view"]["diagnostics"] == invalid, attempt
    # The pre-release single `event` is refused.
    legacy = dict(value)
    del legacy["events"]
    legacy["event"] = {"action": "approved", "at": on_time}
    assert cms_check(client, legacy, "legacy")["agent_view"]["diagnostics"] == invalid


def test_ncci_lines_must_fall_within_the_loaded_quarter(
    daemon: tuple[Running, Secrets, Path], workdir: Path, binary: Path, layer1: Path
) -> None:
    """Regression: a 2026q3 daemon checked a line dated in 2026q4 against its own catalog, which
    lacks the pair added on 2026-10-01, and signed a pass."""
    one, two = quarter_only_pair()
    invalid = [{"code": "input_invalid", "locator": "document"}]

    def check(client: Client, directory: Path, date: str, attempt: str) -> tuple[dict[str, Any], dict[str, Any]]:
        lines = [line(one, date=date), line(two, date=date)]
        status, answer, _ = client.check(
            body({"ncci": {"claims": [{"lines": lines}]}}, "run-quarter", attempt, observe(lines), checks=["ncci"])
        )
        assert status == 200, answer
        return answer, receipt_of(directory, answer)[1]

    running, keys, directory = daemon
    client = running.client(keys.token)
    answer, payload = check(client, directory, SERVICE_DATE, "q4")
    assert codes_of(answer) & {"ptp_modifier_prohibited", "ptp_modifier_required"}, answer
    for date in ("2026-10-01", "2026-12-31"):
        answer, payload = check(client, directory, date, f"q4-{date}")
        assert payload["evaluated"] == {"ncci": 2} and "input_invalid" not in codes_of(answer), (date, answer)
    for date in ("2026-09-30", "2027-01-01", Q3_SERVICE_DATE):
        answer, payload = check(client, directory, date, f"q4-{date}")
        assert answer["agent_view"]["diagnostics"] == invalid and payload["evaluated"] == {"ncci": 0}, (date, answer)

    q3 = workdir / "q3"
    q3.mkdir()
    q3_keys = Secrets()
    q3_daemon = Running(binary, write_config(q3, layer1, q3_keys, quarter="2026q3"), q3_keys)
    try:
        q3_client = q3_daemon.client(q3_keys.token)
        answer, payload = check(q3_client, q3, SERVICE_DATE, "q3-late")
        assert answer["agent_view"] == {"verdict": "fail", "diagnostics": invalid}, answer
        assert payload["quarter"] == "2026q3" and payload["evaluated"] == {"ncci": 0}
        # Control: a line inside 2026q3 is evaluated against that quarter's catalog.
        answer, payload = check(q3_client, q3, Q3_SERVICE_DATE, "q3")
        assert answer["agent_view"] == {"verdict": "pass", "diagnostics": []}, answer
        assert payload["evaluated"] == {"ncci": 2}
    finally:
        q3_daemon.stop()


def test_claims_nested_in_a_pas_request_never_pass(daemon: tuple[Running, Secrets, Path]) -> None:
    """Regression: an unprofiled, text-only Claim inside a nested Bundle entry was never
    validated, and the request was signed as a pass."""
    running, keys, directory = daemon
    client = running.client(keys.token)
    bundle = json.loads(request_document())
    hidden = copy.deepcopy(bundle["entry"][0]["resource"])
    hidden.pop("meta")
    hidden["id"] = "hidden"
    hidden["diagnosis"] = [{"sequence": 1, "diagnosisCodeableConcept": {"text": "made up"}}]
    hidden["item"][0]["productOrService"] = {"text": "anything"}
    bundle["entry"].append({
        "fullUrl": "https://example.test/fhir/Bundle/inner",
        "resource": {
            "resourceType": "Bundle",
            "type": "collection",
            "entry": [{"fullUrl": "https://example.test/fhir/Claim/hidden", "resource": hidden}],
        },
    })
    nested = json.dumps(bundle)
    status, answer, _ = client.check(
        body({"pas": {"request": nested, "response": None}}, "run-nested", "a1", checks=["pas"], observed_request=nested)
    )
    assert status == 200
    assert answer["agent_view"] == {"verdict": "fail", "diagnostics": [{"code": "pas_profile", "locator": "document"}]}, answer
    _, payload, _ = receipt_of(directory, answer)
    assert payload["outcome"] == "fail" and payload["finding_codes"] == ["pas_profile"]


def test_a_slow_client_cannot_delay_other_clients(daemon: tuple[Running, Secrets, Path]) -> None:
    """Regression: connections were served one at a time with a 30 s timeout per read, so a
    client sending one byte every 2 s held the only handler and /v1/health waited past 60 s."""
    running, keys, _ = daemon
    client = running.client(keys.token)
    host, port = running.address.removeprefix("tcp:").rsplit(":", 1)
    head_deadline = 5.0
    slow = socket.create_connection((host, int(port)))
    slow.settimeout(head_deadline + 10)
    connected = time.monotonic()
    stop = threading.Event()

    def trickle() -> None:
        try:
            slow.sendall(b"P")
            for byte in b"OST /v1/check HTTP/1.1\r\nHost: x\r\n":
                if stop.wait(2):
                    return
                slow.sendall(bytes([byte]))
        except OSError:
            return  # the daemon closed the connection

    thread = threading.Thread(target=trickle, daemon=True)
    thread.start()
    try:
        time.sleep(0.5)
        started = time.monotonic()
        status, raw = client.raw("GET", "/v1/health")
        assert (status, json.loads(raw)["status"]) == (200, "ok")
        assert time.monotonic() - started < 2, "health waited on the slow client"
        status, answer, _ = client.check(body(passing_candidate(), "run-slow", "a1", passing_observed()))
        assert status == 200 and answer["agent_view"]["verdict"] == "pass", answer
        # The slow request ends at its head deadline, however its bytes are paced: the daemon
        # answers it and closes the connection.
        reply = b""
        while chunk := slow.recv(4096):
            reply += chunk
        elapsed = time.monotonic() - connected
        head, _, answered = reply.partition(b"\r\n\r\n")
        assert head.startswith(b"HTTP/1.1 400 "), reply
        assert json.loads(answered) == {"api": API, "verdict": "error", "error": "bad_request"}, reply
        assert head_deadline - 0.5 <= elapsed < head_deadline + 3, elapsed
    finally:
        stop.set()
        thread.join(timeout=10)
        slow.close()


def test_the_compose_service_starts_unmodified_on_fresh_volumes(tmp_path: Path, layer1: Path) -> None:
    """Regression: the read-only Compose service had an inline config, which Compose 2.40
    refuses for read-only services, and its image created the socket and audit directories
    0755, so a fresh audit volume was refused by the daemon. The service is started here as
    defined, on fresh named volumes of a new project, and a separate runner container as the
    daemon's user drives all five domains through its socket; the receipts must verify. Runs as
    root in Linux (natively through passwordless sudo, from Windows through WSL) and fails,
    rather than skips, where that is unavailable."""
    import tomllib

    compose = (ROOT / "sandbox" / "compose.eval.yaml").read_text()
    configs = compose[compose.index("\nconfigs:\n") :]
    configs = configs[: configs.index("\nsecrets:\n")]
    assert "content:" not in configs, configs
    assert "file: ${MEDVERIFY_LAYER1_CONFIG:?" in configs, configs
    # The private directories are created 0700 in the build stage and copied by their parents,
    # so each keeps its mode, owned by the daemon's user.
    assert "install -d -m 0700 /out/lib/medverify-audit /out/run/medverify-socket" in compose
    assert "COPY --from=build --chown=65532:65532 /out/lib/ /var/lib/" in compose
    assert "COPY --from=build --chown=65532:65532 /out/run/ /run/" in compose
    assert 'user: "65532:65532"' in compose and "read_only: true" in compose
    # The example configuration names the paths the service mounts.
    example = tomllib.loads((ROOT / "sandbox" / "layer1.daemon.example.toml").read_text())
    assert set(example) == {
        "listen", "signing_key", "quarter", "index_dir", "icd10_set", "audit_dir", "runner_token_sha256", "diagnostic_level",
    }
    assert example["listen"] == "unix:/run/medverify-socket/layer1.sock"
    assert "layer1-socket:/run/medverify-socket" in compose
    assert example["audit_dir"] == "/var/lib/medverify-audit"
    assert "layer1-audit:/var/lib/medverify-audit" in compose
    assert example["signing_key"] == "file:/run/secrets/signing.key" and "target: signing.key" in compose
    assert example["index_dir"] == f"/layer1/{example['quarter']}"
    assert "../.cache/eval/layer1:/layer1:ro" in compose

    keys = Secrets()
    project = f"medverify-l1-{secrets.token_hex(4)}"
    out = tmp_path / "compose"
    secrets_input = f"{keys.seed}\n{keys.token}\n"
    if LINUX:
        assert shutil.which("sudo"), "the Compose leg needs root through passwordless sudo"
        command = ["sudo", "-n", "bash", str(ROOT / "tests" / "compose_fresh_volumes.sh"), str(ROOT), project, str(out)]
    else:
        assert shutil.which("wsl.exe"), "the Compose leg needs WSL with Docker on Windows"
        command = ["wsl.exe", "-u", "root", "--exec", "bash", wsl_path(ROOT / "tests" / "compose_fresh_volumes.sh"),
                   wsl_path(ROOT), project, wsl_path(out)]
    result = subprocess.run(command, input=secrets_input, capture_output=True, text=True, timeout=3600, check=False)
    assert result.returncode == 0 and "compose fresh volumes passed" in result.stdout, (
        result.stdout[-2000:] + result.stderr[-4000:])
    summary = json.loads((out / "summary.json").read_text())
    assert EXPECTED_FAILURES <= set(summary["failure_codes"])
    public_key = (out / "public.key").read_text().strip()
    assert len(summary["receipts"]) == 2
    for receipt_id in summary["receipts"]:
        document = (out / f"{receipt_id}.cose").read_bytes()
        assert hashlib.sha256(document).hexdigest() == receipt_id
        verified = verify_receipt(tmp_path, document, public_key)
        assert verified.returncode == 0, verified.stderr


def wsl_path(path: Path) -> str:
    windows = PureWindowsPath(path.resolve())
    return f"/mnt/{windows.drive[0].lower()}/" + "/".join(windows.parts[1:])


def test_linux_unix_socket_with_a_separate_agent_principal(tmp_path: Path, binary: Path, layer1: Path) -> None:
    """The Linux leg: Unix socket, all five domains, an agent principal denied the key, the
    audit openings and the socket, and a restart on the same socket path. Natively on Linux;
    from Windows through WSL. It has no opt-out."""
    keys = Secrets()
    out = tmp_path / "linux"
    out.mkdir()
    # The throwaway seed and token travel on standard input only: never in an environment, which
    # a child of another principal could inherit, and never on a command line.
    secrets_input = f"{keys.seed}\n{keys.token}\n"
    environment = {name: value for name, value in os.environ.items() if not name.startswith("MEDVERIFY_TEST_")}
    if LINUX:
        result = subprocess.run(
            ["bash", ROOT / "tests" / "linux_boundary.sh", binary, layer1, out],
            input=secrets_input, env=environment, capture_output=True, text=True, timeout=600, check=False,
        )
    else:
        assert shutil.which("wsl.exe"), "the Linux socket leg needs WSL with cargo and python3 on Windows"
        runner = subprocess.run(["wsl.exe", "--exec", "id", "-un"], capture_output=True, text=True, check=True).stdout.strip()
        build = subprocess.run(
            ["wsl.exe", "--cd", str(ROOT), "--exec", "bash", "-lc",
             ('source "$HOME/.cargo/env" && CARGO_TARGET_DIR="$HOME/.cache/medverify-wsl-target" '
              'cargo build --locked --release -p medverify-daemon >&2 && '
              'printf %s "$HOME/.cache/medverify-wsl-target/release/medverify-daemon"')],
            capture_output=True, text=True, timeout=1800, check=False,
        )
        assert build.returncode == 0, build.stderr[-4000:]
        script = (
            f"export MEDVERIFY_RUNNER_USER={runner}; "
            f"bash {json.dumps(wsl_path(ROOT / 'tests' / 'linux_boundary.sh'))} {json.dumps(build.stdout.strip())} "
            f"{json.dumps(wsl_path(layer1))} {json.dumps(wsl_path(out))}"
        )
        assert keys.seed not in script and keys.token not in script
        result = subprocess.run(
            ["wsl.exe", "-u", "root", "--exec", "bash", "-c", script],
            input=secrets_input, env=environment, capture_output=True, text=True, timeout=600, check=False,
        )
    assert result.returncode == 0 and "linux boundary passed" in result.stdout, result.stdout[-2000:] + result.stderr[-4000:]
    summary = json.loads((out / "summary.json").read_text())
    assert EXPECTED_FAILURES <= set(summary["failure_codes"])
    public_key = (out / "public.key").read_text().strip()
    for receipt_id in summary["receipts"]:
        document = (out / "audit" / receipt_id / RECEIPT_FILE).read_bytes()
        result = verify_receipt(tmp_path, document, public_key)
        assert result.returncode == 0, result.stderr


WINDOWS = os.name == "nt"
ACCESS_DENIED = 5


class RestrictedIdentity:
    """This account's token restricted to Everyone, Users and Authenticated Users, with every
    privilege but traverse removed. Windows grants it access only where both the normal and the
    restricted SIDs are allowed, so it stands in for an unprivileged principal that the audit
    policy does not trust. File calls made while it is entered run under it in this thread."""

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        self.ctypes = ctypes
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.advapi32, self.kernel32 = advapi32, kernel32
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        kernel32.FindFirstFileW.restype = wintypes.HANDLE
        kernel32.FindFirstFileW.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p]
        kernel32.FindClose.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.DeleteFileW.argtypes = [wintypes.LPCWSTR]
        advapi32.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
        advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]

        class SidAndAttributes(ctypes.Structure):
            _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

        advapi32.CreateRestrictedToken.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
            ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(SidAndAttributes), ctypes.POINTER(wintypes.HANDLE),
        ]
        advapi32.ImpersonateLoggedOnUser.argtypes = [wintypes.HANDLE]
        process_token = wintypes.HANDLE()
        # TOKEN_ASSIGN_PRIMARY | TOKEN_DUPLICATE | TOKEN_IMPERSONATE | TOKEN_QUERY
        opened = advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0xF, ctypes.byref(process_token))
        assert opened, ctypes.get_last_error()
        sids = (SidAndAttributes * 3)()
        for index, sid in enumerate(("S-1-1-0", "S-1-5-32-545", "S-1-5-11")):
            pointer = ctypes.c_void_p()
            assert advapi32.ConvertStringSidToSidW(sid, ctypes.byref(pointer))
            sids[index].Sid = pointer
        self.token = wintypes.HANDLE()
        # DISABLE_MAX_PRIVILEGE keeps only SeChangeNotifyPrivilege.
        created = advapi32.CreateRestrictedToken(process_token, 0x1, 0, None, 0, None, 3, sids, ctypes.byref(self.token))
        assert created, ctypes.get_last_error()
        kernel32.CloseHandle(process_token)

    def __enter__(self) -> Self:
        assert self.advapi32.ImpersonateLoggedOnUser(self.token), self.ctypes.get_last_error()
        return self

    def __exit__(self, *_: object) -> None:
        assert self.advapi32.RevertToSelf()

    def _failed(self, handle: int | None) -> int:
        if handle is None or handle in (-1, 0xFFFFFFFFFFFFFFFF):
            return int(self.ctypes.get_last_error())
        return 0

    def open(self, path: Path, access: int, disposition: int = 3, flags: int = 0) -> int:
        """0 on success, otherwise the Windows error. 3 = OPEN_EXISTING, 1 = CREATE_NEW."""
        handle = self.kernel32.CreateFileW(str(path), access, 0x7, None, disposition, flags, None)
        error = self._failed(handle)
        if error == 0:
            self.kernel32.CloseHandle(handle)
        return error

    def read(self, path: Path) -> int:
        return self.open(path, 0x80000000)  # GENERIC_READ

    def write(self, path: Path) -> int:
        return self.open(path, 0x40000000)  # GENERIC_WRITE

    def create(self, path: Path) -> int:
        return self.open(path, 0x40000000, disposition=1)

    def change_permissions(self, path: Path) -> int:
        return self.open(path, 0x00040000, flags=0x02000000)  # WRITE_DAC, backup semantics

    def delete(self, path: Path) -> int:
        return 0 if self.kernel32.DeleteFileW(str(path)) else int(self.ctypes.get_last_error())

    def list(self, directory: Path) -> int:
        data = self.ctypes.create_string_buffer(1024)
        handle = self.kernel32.FindFirstFileW(str(directory / "*"), data)
        error = self._failed(handle)
        if error == 0:
            self.kernel32.FindClose(handle)
        return error


def icacls(path: Path, *arguments: str) -> None:
    subprocess.run(["icacls", str(path), *arguments], check=True, capture_output=True)


def set_null_dacl(path: Path) -> None:
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    # SE_FILE_OBJECT; DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION; NULL DACL.
    assert advapi32.SetNamedSecurityInfoW(str(path), 1, 0x4 | 0x80000000, None, None, None, None) == 0


@pytest.mark.skipif(not WINDOWS, reason="Windows audit storage; Linux uses the separate-principal leg")
def test_windows_audit_storage_denies_an_untrusted_identity(daemon: tuple[Running, Secrets, Path]) -> None:
    """Native Windows: a principal the policy does not trust can read a public file but cannot
    list, read, modify or delete the audit root, a published record or a staging remnant, while
    the daemon writes there and the trusted runner, the daemon's account, reads it."""
    running, keys, directory = daemon
    audit = directory / "audit"
    status, answer, _ = running.client(keys.token).check(body(passing_candidate(), "run-acl", "a1", passing_observed()))
    assert status == 200
    record = audit / answer["receipt_sha256"]
    # A staging remnant, created the way the daemon creates one: it inherits from the root.
    remnant = audit / f".staging-{secrets.token_hex(16)}"
    remnant.mkdir()
    (remnant / RECEIPT_FILE).write_bytes(b"staged receipt")
    (remnant / OPENING_FILE).write_text("{}")
    public = directory / "public.txt"
    public.write_text("public")
    icacls(public, "/grant", "*S-1-1-0:R")

    identity = RestrictedIdentity()
    with identity:
        control = identity.read(public)
        results = {
            "list root": identity.list(audit),
            "list record": identity.list(record),
            "list staging": identity.list(remnant),
            "create in root": identity.create(audit / "planted.json"),
            "re-permission root": identity.change_permissions(audit),
        }
        for label, folder in (("record", record), ("staging", remnant)):
            for name in (RECEIPT_FILE, OPENING_FILE):
                results[f"read {label}/{name}"] = identity.read(folder / name)
                results[f"write {label}/{name}"] = identity.write(folder / name)
                results[f"delete {label}/{name}"] = identity.delete(folder / name)
    assert control == 0, f"the restricted identity cannot read a public file (error {control})"
    assert results == {name: ACCESS_DENIED for name in results}, results
    assert not (audit / "planted.json").exists()
    # The trusted runner, the daemon's own account, reads the complete record.
    stored = read_record(audit, answer["receipt_sha256"])
    assert stored is not None
    assert verify_receipt(directory, stored[0], running.public_key).returncode == 0
    assert stored[1]["receipt_sha256"] == answer["receipt_sha256"]


@pytest.mark.skipif(not WINDOWS, reason="Windows audit storage")
def test_windows_unsafe_audit_roots_fail_before_serving(workdir: Path, binary: Path, layer1: Path) -> None:
    """Regression: the daemon served from an audit directory with inherited permissions. An
    existing root that grants another identity access, has a null DACL or is a junction is refused
    before serving and by check-config, and is left unchanged."""
    keys = Secrets()

    def refused(audit: Path, message: str) -> None:
        config = write_config(workdir, layer1, keys)
        config.write_text(config.read_text().replace(json.dumps(str(workdir / "audit")), json.dumps(str(audit))))
        before = subprocess.run(["icacls", str(audit)], check=True, capture_output=True, text=True).stdout
        for arguments in ((), ("check-config",)):
            result = run_once(binary, config, keys, *arguments)
            assert result.returncode == 1, (audit, arguments, result)
            assert "listening" not in result.stdout and "configuration valid" not in result.stdout
            assert message in result.stderr and "panicked" not in result.stderr, (audit, arguments, result.stderr)
        assert subprocess.run(["icacls", str(audit)], check=True, capture_output=True, text=True).stdout == before

    for grant in ("*S-1-1-0:(OI)(CI)R", "*S-1-5-32-545:(OI)(IO)R", "*S-1-5-11:(M)"):
        audit = workdir / f"open-{len(grant)}"
        audit.mkdir()
        icacls(audit, "/grant", grant)
        refused(audit, "grants access to an identity other than this account")
    null = workdir / "null-dacl"
    null.mkdir()
    set_null_dacl(null)
    refused(null, "missing or null")
    junction = workdir / "junction"
    subprocess.run(["cmd", "/C", "mklink", "/J", str(junction), str(workdir)], check=True, capture_output=True)
    refused(junction, "link or junction")
    # A private root is accepted by both paths.
    config = write_config(workdir, layer1, keys)
    assert run_once(binary, config, keys, "check-config").returncode == 0
    Running(binary, config, keys).stop()
    assert (workdir / "audit").is_dir()
