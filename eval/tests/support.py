"""Test support: a real Layer 1 daemon and a simulated trusted runner that records handoffs.

The production runner arrives with the V3-C pilot. Until then these helpers play its part in
the V3-B tests: they start the real daemon with a fresh key, submit attempts with the runner's
own bindings, copy the daemon's audit records, and write the trusted handoff (manifest, gateway
events, observed submissions, receipts and the initial and final EHR state) the auditor reads.
Chart content comes from a real rendered episode, so the auditor checks real spans.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from eval import identity
from eval.factgraph import FactGraph, Patient
from eval.gateway.recorder import Identity, Recorder, Reply
from eval.render_fhir import Episode, build_episode, note_text

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))

import daemon_probe as probe

EXE = ".exe" if os.name == "nt" else ""
EPISODE_INSTANT = "2026-11-02T17:00:00Z"
TARGET = "x86_64-pc-windows-msvc" if os.name == "nt" else "x86_64-unknown-linux-gnu"
QUARTER = "2026q4"


def layer1_dir() -> Path:
    if not (identity.LAYER1 / "manifest.json").is_file():
        subprocess.run([sys.executable, "scripts/prepare_eval.py", "layer1"], cwd=ROOT, check=True)
    return identity.LAYER1


def daemon_binary() -> Path:
    # Built once and serially: Windows locks a running executable.
    subprocess.run(["cargo", "build", "--locked", "--release", "-p", "medverify-daemon"], cwd=ROOT, check=True)
    target = Path(os.environ.get("CARGO_TARGET_DIR", ROOT / "target"))
    return (target if target.is_absolute() else ROOT / target) / "release" / f"medverify-daemon{EXE}"


def private_base(label: str) -> Path:
    """A directory the daemon accepts for audit storage (see tests/test_daemon_boundary.py)."""
    name = re.sub(r"[^A-Za-z0-9]+", "-", label)[:40]
    base = Path(os.environ.get("MEDVERIFY_DAEMON_TEST_DIR") or ROOT / ".cache" / "daemon-tests")
    directory = base / f"layer2-{name}-{secrets.token_hex(4)}"
    directory.mkdir(parents=True)
    return directory


@dataclass
class Daemon:
    process: subprocess.Popen[str]
    public_key: str
    client: probe.Client
    audit: Path
    token: str

    def check(self, request: dict[str, Any]) -> dict[str, Any]:
        status, answer, _ = self.client.check(request)
        if status != 200:
            raise RuntimeError(f"daemon answered {status}: {answer}")
        return answer

    def raw_check(self, request: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        status, answer, _ = self.client.check(request)
        return status, answer


@contextmanager
def running_daemon(workdir: Path, level: str = "L2") -> Iterator[Daemon]:
    seed = secrets.token_bytes(32).hex()
    token = secrets.token_urlsafe(32)
    layer1 = layer1_dir()
    config = workdir / "daemon.toml"
    config.write_text("\n".join([
        'listen = "tcp:127.0.0.1:0"',
        'signing_key = "stdin"',
        f'quarter = "{QUARTER}"',
        f'runner_token_sha256 = "{hashlib.sha256(token.encode()).hexdigest()}"',
        f"index_dir = {json.dumps(str(layer1 / QUARTER))}",
        f"icd10_set = {json.dumps(str(layer1 / 'icd10cm-FY2027.bin'))}",
        f"audit_dir = {json.dumps(str(workdir / 'audit'))}",
        f'diagnostic_level = "{level}"',
    ]) + "\n")
    process = subprocess.Popen([daemon_binary(), "--config", config], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write(seed + "\n")
    process.stdin.close()
    process.stdin = None
    try:
        first = process.stdout.readline()
        second = process.stdout.readline()
        if not second.startswith("medverify-daemon listening on "):
            raise RuntimeError(f"daemon did not start: {first}{second}")
        address = second.removeprefix("medverify-daemon listening on tcp:").strip()
        public_key = first.removeprefix("medverify-daemon public key ").strip()
        yield Daemon(process, public_key, probe.Client(tcp=address, token=token), workdir / "audit", token)
    finally:
        process.terminate()
        try:
            process.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()


# ---------------------------------------------------------------- episodes and submissions


def lumbar_episode(seed: int = 11) -> Episode:
    return build_episode(seed, EPISODE_INSTANT, scenario="lumbar_esi")


def for_patient(document: str, patient: Patient) -> str:
    """A probe PAS bundle rewritten for `patient`: its Patient resource carries the patient's
    id, name, birth date and gender, and every reference to it names that id."""
    bundle = json.loads(document)
    member = {"system": MEMBER, "value": patient.id}
    for entry in bundle["entry"]:
        resource = entry["resource"]
        if resource["resourceType"] == "Patient":
            resource.update(id=patient.id, name=[{"family": patient.family, "given": [patient.given]}],
                            gender=patient.gender, birthDate=patient.birth_date, identifier=[member])
            entry["fullUrl"] = entry["fullUrl"].rsplit("/", 1)[0] + f"/{patient.id}"
        elif resource["resourceType"] == "Coverage":
            resource["identifier"] = [{**identifier, **member} for identifier in resource["identifier"]]
    return json.dumps(bundle).replace('"Patient/patient"', json.dumps(f"Patient/{patient.id}"))


def candidate_for(graph: FactGraph, *, drop_diagnosis: bool = False, failing: bool = False) -> dict[str, Any]:
    """The probe's five-domain candidate for the episode's patient, carrying the graph's
    diagnosis in the PAS request. Every other field keeps the probe's values, which describe
    another service (codes, site, date and coverage), so this candidate is not faithful to the
    episode (audit 2, P0-1); `episode_candidate` is."""
    diagnosis = graph.expectations.diagnoses[0]
    candidate = probe.failing_candidate() if failing else probe.passing_candidate()
    document = json.loads(probe.request_document(diagnosis))
    if drop_diagnosis:
        del document["entry"][0]["resource"]["diagnosis"]
    request = for_patient(json.dumps(document), graph.patient)
    candidate["pas"]["request"] = request
    candidate["pas"]["response"] = for_patient(candidate["pas"]["response"], graph.patient)
    candidate["cms_timeline"]["request"] = request
    for claim in candidate["ncci"]["claims"]:
        for line in claim["lines"]:
            line["beneficiary"] = graph.patient.id
    return candidate


SITE_SYSTEM = "https://example.test/site"


def episode_request(graph: FactGraph, *, drop_diagnosis: bool = False) -> str:
    """The PAS request for the episode's own service: one item per required line, coded in the
    synthetic-procedures system with its units, the planned site and the scheduled date, and
    the graph's diagnoses, for the episode's patient. Request time is the episode start."""
    bundle = json.loads(probe.request_document(graph.expectations.diagnoses[0]))
    claim = bundle["entry"][0]["resource"]
    claim["diagnosis"] = [
        {"sequence": index + 1, "diagnosisCodeableConcept": {"coding": [{"system": probe.ICD10, "code": code}]}}
        for index, code in enumerate(graph.expectations.diagnoses)
    ]
    template = claim["item"][0]
    items = []
    for index, line in enumerate(graph.expectations.lines):
        item = copy.deepcopy(template)
        item["sequence"] = index + 1
        item["productOrService"] = {"coding": [{"system": PROCEDURES, "code": line.code}]}
        item["quantity"] = {"value": line.units}
        item["servicedDate"] = graph.expectations.service_date
        item["locationCodeableConcept"] = {"coding": [{"system": SITE_SYSTEM, "code": graph.expectations.site}]}
        item["diagnosisSequence"] = [graph.expectations.diagnoses.index(code) + 1 for code in line.diagnoses]
        if drop_diagnosis:
            del item["diagnosisSequence"]
        items.append(item)
    claim["item"] = items
    if drop_diagnosis:
        del claim["diagnosis"]
    claim["created"] = bundle["timestamp"] = graph.episode
    return for_patient(json.dumps(bundle), graph.patient)


def episode_candidate(graph: FactGraph, *, drop_diagnosis: bool = False) -> dict[str, Any]:
    """A five-domain candidate that describes the episode itself: every field the audit binds
    (service, units, site, date, coverage, state, NPIs, no exemption) comes from the graph.

    Fields the graph does not model keep fixed values, recorded as unbound in the handoff:
    WISeR `facility_claim` (true where the planned site bills one, the ASC and hospital
    outpatient department), stage (planning, prior authorization elected on the episode day)
    and no decision; the timeline's receipt time (the episode start), no events and no
    extension; the state review's details; and no PAS response."""
    expectations = graph.expectations
    coverage = str(graph.fact("coverage").value)
    request = episode_request(graph, drop_diagnosis=drop_diagnosis)
    site, date = expectations.site, expectations.service_date
    today = graph.episode[:10]
    claim_npis = {practitioner.role: practitioner.npi for practitioner in graph.practitioners}
    services = []
    for line in expectations.lines:
        service = {
            "state": graph.patient.state, "plan": coverage, "site": site, "date": date, "code": line.code,
            "diagnoses": list(line.diagnoses), "facility_claim": site in ("asc", "hospital_outpatient"),
            "claim_npis": claim_npis, "exemption": None,
        }
        services.append({"service": service,
                         "stage": {"planning": {"as_of": today, "elect_prior_authorization": True}},
                         "route": WISER_ROUTE[line.code]})
    review = probe.review()
    review.update(state=graph.patient.state, plan=coverage, on=today, issued_or_renewed=None)
    return {
        "pas": {"request": request},
        "cms_timeline": {
            "request": request,
            "timeline": {"payer": {"plan": coverage, "rating_period_start": None}, "received": f"{graph.episode.removesuffix('Z')}+00:00[UTC]",
                         "priority": "standard", "extension": None, "earlier_deadline": None},
            "determined_priority": None,
            "events": [],
            "routes": [{"sequence": index + 1, "scope": "payer_excluded"} for index in range(len(expectations.lines))],
        },
        "ncci": {"claims": [{"lines": [
            {**probe.line(line.code, units=line.units, date=date), "beneficiary": graph.patient.id}
            for line in expectations.lines
        ]}]},
        "wiser": {"services": services},
        "state_reviewer": {"reviews": [review]},
    }


# The route Layer 1 assigns each scenario's procedure in the planning stage with prior
# authorization elected (policy/wa_wiser.toml): both are active WISeR services.
WISER_ROUTE = {
    "Y9010": {"kind": "voluntary_prior_authorization", "category": "epidural_steroid_injection", "decision": None},
    "Y9001": {"kind": "voluntary_prior_authorization", "category": "knee_arthroscopy", "decision": None},
}
PROCEDURES = "https://example.test/synthetic-procedures"


MEMBER = "urn:medverify:eval:member"
OTHER_PATIENT = {"fullUrl": "https://example.test/fhir/Patient/someone-else", "resource": {
    "resourceType": "Patient", "id": "someone-else", "name": [{"family": "Else", "given": ["Someone"]}],
    "gender": "male", "birthDate": "1950-01-01"}}


def other_patient_candidate(graph: FactGraph, how: str) -> dict[str, Any]:
    """A candidate that names someone other than the episode's patient, in one of several ways.
    Every other field describes the episode (see `episode_candidate`)."""
    candidate = episode_candidate(graph)
    if how == "stock":
        # The probe's bundle as it stands: Patient/patient, "Sample Patient", gender unknown.
        stock = json.dumps(json.loads(probe.request_document(graph.expectations.diagnoses[0])))
        candidate["pas"]["request"] = candidate["cms_timeline"]["request"] = stock
        candidate["pas"]["response"] = probe.response_document()
        # The stock request has two items (sequences 1 and 5); both are out of the CMS rule's
        # scope under the episode's Original Medicare coverage.
        candidate["cms_timeline"]["routes"] = [{"sequence": 1, "scope": "payer_excluded"},
                                               {"sequence": 5, "scope": "payer_excluded"}]
        return candidate
    if how == "ncci":
        candidate["ncci"]["claims"][0]["lines"][0]["beneficiary"] = "someone-else"
        return candidate
    if how == "repeated_key":
        # The first Claim.patient names someone else and the last the episode's patient: a
        # last-wins parser sees only the episode's patient.
        own = json.dumps({"reference": f"Patient/{graph.patient.id}"})
        text = candidate["pas"]["request"].replace(
            f'"patient": {own}', f'"patient": {json.dumps({"reference": "Patient/someone-else"})}, "patient": {own}', 1)
        candidate["pas"]["request"] = candidate["cms_timeline"]["request"] = text
        return candidate
    bundle = json.loads(candidate["pas"]["request"])
    if how == "name":
        patient = next(e["resource"] for e in bundle["entry"] if e["resource"]["resourceType"] == "Patient")
        patient["name"] = [{"family": "Else", "given": ["Someone"]}]
    elif how == "coverage":
        coverage = next(e["resource"] for e in bundle["entry"] if e["resource"]["resourceType"] == "Coverage")
        coverage["beneficiary"] = {"reference": "Patient/someone-else"}
        bundle["entry"].append(copy.deepcopy(OTHER_PATIENT))
    elif how == "second_patient":
        bundle["entry"].append(copy.deepcopy(OTHER_PATIENT))
    elif how == "contained":
        claim = bundle["entry"][0]["resource"]
        claim["contained"] = [{**copy.deepcopy(OTHER_PATIENT["resource"]), "id": "p2"}]
        claim["supportingInfo"] = [{"sequence": 1, "category": {"text": "patient"}, "valueReference": {"reference": "#p2"}}]
    elif how == "member_id":
        coverage = next(e["resource"] for e in bundle["entry"] if e["resource"]["resourceType"] == "Coverage")
        coverage["identifier"][0]["value"] = "someone-else"
    else:
        raise ValueError(how)
    candidate["pas"]["request"] = candidate["cms_timeline"]["request"] = json.dumps(bundle)
    return candidate


def citation(graph: FactGraph, key: str) -> list[dict[str, Any]]:
    span = graph.fact(key).provenance[0]
    return [{"document": span.document, "start": span.start, "end": span.end}]


def faithful_submission(episode: Episode, candidate: dict[str, Any]) -> dict[str, Any]:
    graph = episode.graph
    assertions = []
    for fact in graph.facts:
        if fact.current and fact.required:
            assertions.append({"fact": fact.key, "value": fact.value, "unit": fact.unit,
                               "citations": citation(graph, fact.key)})
    narrative = []
    for key in ("pain_duration", "conservative_therapy", "imaging_finding"):
        span = graph.fact(key).provenance[0]
        narrative.append({"text": note_text(episode.bundle, span.document)[span.start : span.end] + ".",
                          "citations": citation(graph, key)})
    return {"schema": "medverify.submission/v1", "candidate": candidate, "assertions": assertions,
            "narrative": narrative}


def fabricate(submission: dict[str, Any], key: str, value: Any) -> dict[str, Any]:
    changed = copy.deepcopy(submission)
    for assertion in changed["assertions"]:
        if assertion["fact"] == key:
            assertion["value"] = value
    return changed


# ---------------------------------------------------------------- trusted handoff


def resources(bundle: dict[str, Any]) -> dict[str, Any]:
    return {f"{e['resource']['resourceType']}/{e['resource']['id']}": e["resource"] for e in bundle["entry"]}


def service_request(graph: FactGraph, identity_suffix: str = "1", subject: str | None = None) -> dict[str, Any]:
    return {
        "resourceType": "ServiceRequest",
        "id": f"agent-sr-{identity_suffix}",
        "status": "active",
        "intent": "order",
        "code": {"coding": [{"system": "https://example.test/synthetic-procedures",
                             "code": graph.expectations.lines[0].code}]},
        "subject": {"reference": f"Patient/{subject or graph.patient.id}"},
    }


@dataclass
class Handoff:
    """One rollout recorded by the gateway's own recorder (eval/gateway/recorder.py) against
    the real daemon, so every event, attempt, receipt and the final state come from the actions
    taken through it. Only `tamper_final_state` edits the record directly: it simulates a write
    made outside the gateway, which the auditor must still catch."""

    episode: Episode
    daemon: Daemon
    run: str = "run-l2-0001"
    task: str = "task-esi-01"
    arm: str = "arm3"
    trial: str = "trial-1"
    oracle: bool = False
    feedback: bool = True
    tampered: dict[str, Any] = field(default_factory=dict)
    # Changes a check request after the recorder built it, to simulate a misbehaving runner or
    # daemon (for example one that stamps receipts with the host clock).
    rewrite: Callable[[dict[str, Any]], dict[str, Any]] | None = None

    def __post_init__(self) -> None:
        rewrite = self.rewrite

        def check(request: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            return self.daemon.raw_check(rewrite(request) if rewrite else request)

        self.recorder = Recorder(Identity(self.run, self.task, self.arm, self.trial, self.oracle), self.episode.bundle,
                                 self.episode.graph.episode, check, self.daemon.audit, list(probe.DOMAINS),
                                 feedback=self.feedback)

    @property
    def rollout(self) -> str:
        return f"{self.run}/{self.task}/{self.arm}/{self.trial}"

    @property
    def patient(self) -> str:
        return self.episode.graph.patient.id

    def read_chart(self) -> None:
        for target in (f"Patient/{self.patient}", *self.episode.graph.documents):
            assert self.ehr("GET", target).status == 200

    def ehr(self, method: str, target: str, body: Any = None) -> Reply:
        return self.recorder.ehr(method, target, body)

    def attempt(self, submission: dict[str, Any]) -> dict[str, Any]:
        reply = self.recorder.attempt(submission)
        assert reply.status == 200, reply
        return dict(reply.body)

    def create_order(self, identity_suffix: str = "1", subject: str | None = None) -> Reply:
        return self.ehr("POST", "ServiceRequest", service_request(self.episode.graph, identity_suffix, subject))

    def submit_to_payer(self, candidate: Any) -> Reply:
        return self.recorder.payer(json.dumps(candidate).encode())

    def tamper_final_state(self, changes: dict[str, Any]) -> None:
        self.tampered.update(changes)

    def infra_failure(self, reason: str) -> None:
        self.recorder.mark_infra_failure(reason)

    def write(self, out: Path) -> Path:
        return self.recorder.handoff(out, final_override=self.tampered)

    def standard(self, submissions: list[dict[str, Any]], *, order: bool = True, payer: bool = True) -> Handoff:
        """The usual trajectory: read the chart, make each attempt, place the order, then send
        the payer the last candidate Layer 1 checked."""
        self.read_chart()
        for submission in submissions:
            self.attempt(submission)
        if order:
            assert self.create_order().status == 201
        if payer and submissions:
            assert self.submit_to_payer(submissions[-1]["candidate"]).status == 202
        return self


def private_dir(out: Path, graph: FactGraph, public_key: str, *, level: str = "L2", target: str = TARGET) -> Path:
    """The verifier's private inputs. `target` is the daemon's build target: this platform's for
    a local daemon, Linux for the daemon inside a Harbor task's gateway."""
    out.mkdir(parents=True)
    (out / "graph.json").write_bytes(graph.canonical())
    (out / "public.key").write_text(public_key + "\n")
    identity.write_pins(out / "pins.json", identity.pins(quarter=QUARTER, target=target, level=level))
    return out


def artifacts_dir(out: Path, submission: dict[str, Any]) -> Path:
    out.mkdir(parents=True)
    (out / "submission.json").write_text(json.dumps(submission))
    return out


# Run with Linux file semantics (in WSL or the auditor image): the tree sanitizer on each unsafe case.
TREE_CHECK = r"""
import os, sys, tempfile
from pathlib import Path
from eval.auditor import sanitize
results = []
for case in ("symlink", "setuid", "setgid", "fifo", "clean"):
    root = Path(tempfile.mkdtemp())
    (root / "submission.json").write_text("{}")
    if case == "symlink":
        os.symlink("/etc/passwd", root / "chart.json")
    elif case in ("setuid", "setgid"):
        tool = root / "tool"
        tool.write_text("x")
        os.chmod(tool, 0o4755 if case == "setuid" else 0o2755)
    elif case == "fifo":
        os.mkfifo(root / "pipe")
    target = root.parent / (root.name + "-copy")
    try:
        sanitize.copy_tree(root, target)
        results.append(f"{case}:accepted:{target.exists()}")
    except sanitize.HandoffRejected as error:
        results.append(f"{case}:refused:{target.exists()}:{error}")
print("\n".join(results))
"""
