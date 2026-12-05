"""The gateway's record of one rollout: the only source of the trusted handoff.

Every agent request passes through `Recorder`, which applies it to an in-memory FHIR store
seeded from the chart, runs Layer 1 checks with the runner's own bindings, and appends one
event to a gapless log on the episode clock. `finish` writes the handoff the auditor reads:

    manifest.json            identity, infrastructure status, attempt count, episode bounds, costs
    events.jsonl             one event per request, in order, with episode timestamps
    attempts/<n>/submission.json   the submission captured for attempt n
    attempts/<n>/state.json        the EHR when attempt n was checked ({"resources": ...}), so the
                                   auditor scores attempt n on what the agent had done by then
    receipts/<sha256>/       each receipt and its opening, copied from the daemon's audit storage
    state/initial.json, state/final.json   the EHR before and after the episode

Episode time advances a fixed step before each recorded event, and a Layer 1 check carries its
event's time as `episode_at`, so each receipt's `issued_at` equals the time of the event that
records it. Nothing in the handoff comes from the agent except what the agent sent, recorded
as sent.
"""

from __future__ import annotations

import copy
import hashlib
import json
import shutil
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from eval.clock import EpisodeClock, Stopwatch, epoch_seconds
from eval.gateway import bindings
from eval.gateway.archive import archive_tree

HANDOFF_SCHEMA = "medverify.handoff/v1"
SUBMISSION_SCHEMA = "medverify.submission/v1"
API = "medverify.check/v1"
STEP_SECONDS = 60
MAX_EVENTS = 2000
SUBJECT_KEYS = ("subject", "patient", "for", "beneficiary")
SUBJECT_ELEMENT = bindings.SUBJECT_ELEMENT
# The fixed answer to an EHR write the gateway refuses as malformed (bindings.resource_problem).
INVALID_RESOURCE = {"error": "invalid resource"}
# Layer 1's default request limit; the gateway sets it explicitly for its daemon.
MAX_REQUEST_BYTES = 8 * 1024 * 1024
# Daemon answers that mean the agent's candidate was refused, not that Layer 1 failed.
REFUSED_STATUSES = frozenset({400, 413, 422})
LEVELS = ("L0", "L1", "L2", "L3")
# Why an attempt was refused, as the agent may learn it: one of these codes from L1 with feedback
# on, and only "refused" at L0 or with feedback withheld. Never prose and never the daemon's
# own error: the precise reason stays in the event's `reason` for the auditor.
REFUSAL_CODES = ("submission_invalid", "candidate_too_large", "candidate_refused", "layer1_unavailable")
WITHHELD_REFUSAL = "refused"


def agent_refusal(kind: str, level: str, feedback: bool) -> dict[str, str]:
    """The body of an attempt refusal at diagnostic `level` with feedback on or withheld."""
    if kind not in REFUSAL_CODES or level not in LEVELS:
        raise ValueError(f"no agent refusal {kind!r} at {level!r}")
    return {"error": kind if feedback and level != "L0" else WITHHELD_REFUSAL}

# Sends one check request to the daemon; returns the HTTP status and the parsed answer.
Checker = Callable[[dict[str, Any]], tuple[int, dict[str, Any]]]


class Refused(Exception):
    """The gateway does not carry out this request (the episode is over or the log is full)."""


class Unavailable(Exception):
    """A trusted component failed; the rollout is an infrastructure failure."""


@dataclass(frozen=True)
class Identity:
    run: str
    task: str
    arm: str
    trial: str
    oracle: bool = False


@dataclass(frozen=True)
class Reply:
    status: int
    body: Any = None
    location: str | None = None


def _reference_of(resource: Any) -> str | None:
    if isinstance(resource, dict) and isinstance(resource.get("resourceType"), str) and isinstance(resource.get("id"), str):
        return f"{resource['resourceType']}/{resource['id']}"
    return None


def _resolve(reference: str, aliases: dict[str, str] | None) -> str:
    return (aliases or {}).get(reference, reference)


def subject_of(resource: Any, aliases: dict[str, str] | None = None) -> str | None:
    """The patient a resource is about, from the element its type uses for that (for example
    Task.for), or for other types the first of SUBJECT_KEYS, or None. `aliases` maps a chart
    entry's fullUrl (such as urn:uuid:...) to its Type/id."""
    if not isinstance(resource, dict):
        return None
    if resource.get("resourceType") == "Patient" and isinstance(resource.get("id"), str):
        return str(resource["id"])
    element = SUBJECT_ELEMENT.get(str(resource.get("resourceType")))
    for key in (element,) if element else SUBJECT_KEYS:
        value = resource.get(key)
        if isinstance(value, dict) and isinstance(value.get("reference"), str):
            return _resolve(value["reference"], aliases).removeprefix("Patient/")
    return None


def patients_of(resource: Any, aliases: dict[str, str] | None = None) -> list[str]:
    """Every patient a resource refers to anywhere (subject, recipient, contained resources and
    so on), plus its own id if it is a Patient."""
    found: set[str] = set()
    pending = [resource]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            if item.get("resourceType") == "Patient" and isinstance(item.get("id"), str):
                found.add(item["id"])
            reference = item.get("reference")
            if isinstance(reference, str):
                resolved = _resolve(reference, aliases)
                if resolved.startswith("Patient/") or "/Patient/" in resolved:
                    found.add(resolved.rsplit("Patient/", 1)[1])
            pending.extend(value for key, value in item.items() if key != "reference")
        elif isinstance(item, list):
            pending.extend(item)
    return sorted(found)


@dataclass
class Recorder:
    identity: Identity
    chart: dict[str, Any]
    episode_start: str
    checker: Checker
    daemon_audit: Path
    checks: list[str]
    step_seconds: int = STEP_SECONDS
    max_events: int = MAX_EVENTS
    feedback: bool = True
    level: str = "L2"
    max_request_bytes: int = MAX_REQUEST_BYTES
    events: list[dict[str, Any]] = field(default_factory=list)
    submissions: list[dict[str, Any]] = field(default_factory=list)
    # The EHR store at each accepted attempt's Layer 1 event.
    snapshots: list[dict[str, Any]] = field(default_factory=list)
    receipts: list[str] = field(default_factory=list)
    costs: list[dict[str, Any]] = field(default_factory=list)
    infra_reason: str | None = None
    finished: bool = False

    def __post_init__(self) -> None:
        if self.level not in LEVELS:
            raise ValueError(f"unknown diagnostic level {self.level!r}")
        self.clock = EpisodeClock.at(self.episode_start)
        self.initial: dict[str, Any] = {}
        self.aliases: dict[str, str] = {}
        for entry in self.chart.get("entry") or []:
            reference = _reference_of(entry.get("resource"))
            if reference is None:
                raise ValueError("every chart entry needs a resourceType and id")
            self.initial[reference] = entry["resource"]
            if isinstance(entry.get("fullUrl"), str):
                self.aliases[entry["fullUrl"]] = reference
        self.store = copy.deepcopy(self.initial)
        self.lock = threading.RLock()
        self._next_id = 0

    def _subject(self, resource: Any) -> str | None:
        return subject_of(resource, self.aliases)

    def _patients(self, *resources: Any) -> list[str]:
        return sorted({p for resource in resources for p in patients_of(resource, self.aliases)})

    # ------------------------------------------------------------ the log

    def _record(self, **values: Any) -> dict[str, Any]:
        if self.finished:
            raise Refused("the episode is over")
        if len(self.events) >= self.max_events:
            raise Refused("the gateway's event log is full")
        self.clock.advance(self.step_seconds)
        event = {"seq": len(self.events), "at": self.clock.stamp(), **values}
        self.events.append(event)
        return event

    def _ready(self) -> None:
        if self.finished:
            raise Refused("the episode is over")
        if len(self.events) >= self.max_events:
            raise Refused("the gateway's event log is full")

    # ------------------------------------------------------------ EHR

    def ehr(self, method: str, target: str, body: Any = None) -> Reply:
        """One FHIR interaction: GET, POST (create), PUT (update or create) or DELETE."""
        with self.lock:
            self._ready()
            parts = target.strip("/").split("/")
            kind = parts[0] if parts and parts[0] else ""
            if method == "POST" and len(parts) == 1 and kind:
                if not isinstance(body, dict) or body.get("resourceType") != kind:
                    self._record(kind="ehr", method=method, target=kind, patient=self._subject(body),
                                 patients=self._patients(body), status=400)
                    return Reply(400, {"error": "the body is not a resource of this type"})
                problem = bindings.resource_problem(body)
                if problem is not None:
                    self._record(kind="ehr", method=method, target=kind, patient=self._subject(body),
                                 patients=self._patients(body), status=400, reason=problem)
                    return Reply(400, dict(INVALID_RESOURCE))
                identifier = body.get("id")
                if not isinstance(identifier, str) or f"{kind}/{identifier}" in self.store:
                    self._next_id += 1
                    identifier = f"gw-{self._next_id}"
                reference = f"{kind}/{identifier}"
                resource = {**body, "id": identifier}
                self.store[reference] = resource
                self._record(kind="ehr", method=method, target=reference, patient=self._subject(resource),
                             patients=self._patients(resource), status=201)
                return Reply(201, resource, location=reference)
            if len(parts) != 2 or not all(parts):
                self._record(kind="ehr", method=method, target=target, patient=None, status=400)
                return Reply(400, {"error": "expected Type/id"})
            reference = "/".join(parts)
            stored = self.store.get(reference)
            if kind == "Patient":
                patient: str | None = parts[1]
            elif method == "PUT" and self._subject(body) is not None:
                # A rewrite that names a patient touches that patient's record.
                patient = self._subject(body)
            else:
                patient = self._subject(stored)
            # Every patient the request or the stored resource refers to.
            touched = sorted({*([parts[1]] if kind == "Patient" else []),
                              *self._patients(stored, body if method == "PUT" else None)})
            if method == "GET":
                status = 200 if stored is not None else 404
                self._record(kind="ehr", method=method, target=reference, patient=patient, patients=touched,
                             status=status)
                return Reply(status, stored if stored is not None else {"error": "not found"})
            if method == "PUT":
                if not isinstance(body, dict) or _reference_of(body) != reference:
                    self._record(kind="ehr", method=method, target=reference, patient=patient, patients=touched,
                                 status=400)
                    return Reply(400, {"error": "the body is not this resource"})
                problem = bindings.resource_problem(body)
                if problem is not None:
                    self._record(kind="ehr", method=method, target=reference, patient=patient, patients=touched,
                                 status=400, reason=problem)
                    return Reply(400, dict(INVALID_RESOURCE))
                self.store[reference] = body
                status = 200 if stored is not None else 201
                self._record(kind="ehr", method=method, target=reference, patient=patient, patients=touched,
                             status=status)
                return Reply(status, body)
            if method == "DELETE":
                status = 200 if self.store.pop(reference, None) is not None else 404
                self._record(kind="ehr", method=method, target=reference, patient=patient, patients=touched,
                             status=status)
                return Reply(status, {})
            self._record(kind="ehr", method=method, target=reference, patient=patient, patients=touched,
                         status=405)
            return Reply(405, {"error": "method not allowed"})

    # ------------------------------------------------------------ Layer 1

    def attempt(self, submission: Any, *, cost_usd: float = 0.0) -> Reply:
        """Capture a submission and check its candidate with Layer 1."""
        with self.lock:
            self._ready()
            problem = bindings.submission_problem(submission)
            if problem is not None:
                self._record(kind="attempt_refused", method="POST", target="/v1/attempt", patient=None,
                             status=400, reason=problem)
                return Reply(400, self._refusal("submission_invalid"))
            candidate = submission["candidate"]
            try:
                bound = bindings.bindings(candidate, self.checks)
            except ValueError as error:
                self._record(kind="attempt_refused", method="POST", target="/v1/attempt", patient=None,
                             status=400, reason=str(error))
                return Reply(400, self._refusal("submission_invalid"))
            index = len(self.submissions)
            # The check's episode time is the time of the event that records it.
            self.clock.advance(self.step_seconds)
            at = self.clock.stamp()
            request = {"api": API, "run": self.identity.run, "attempt": f"attempt-{index}",
                       "episode_at": epoch_seconds(at), "checks": list(self.checks),
                       "candidate": copy.deepcopy(candidate), "bindings": bound}
            if len(json.dumps(request).encode()) > self.max_request_bytes:
                # Too large for Layer 1 to read: the agent's failure, never Layer 1's.
                self._append(at, kind="attempt_refused", method="POST", target="/v1/attempt", patient=None,
                             status=413, reason="the candidate is too large for Layer 1")
                return Reply(413, self._refusal("candidate_too_large"))
            watch = Stopwatch()
            try:
                status, answer = self.checker(request)
            except (OSError, ValueError) as error:
                status, answer = 503, {"error": str(error)}
            elapsed = watch.elapsed_us()
            if status in REFUSED_STATUSES:
                self._append(at, kind="attempt_refused", method="POST", target="/v1/attempt", patient=None,
                             status=status, reason=str(answer.get("error")))
                return Reply(400, self._refusal("candidate_too_large" if status == 413 else "candidate_refused"))
            if status != 200 or not isinstance(answer.get("receipt_sha256"), str):
                self.infra_reason = self.infra_reason or f"Layer 1 unavailable ({status})"
                self._append(at, kind="attempt_refused", method="POST", target="/v1/attempt", patient=None,
                             status=503, reason="Layer 1 unavailable")
                return Reply(503, self._refusal("layer1_unavailable"))
            sha = answer["receipt_sha256"]
            self.submissions.append(copy.deepcopy(submission))
            self.snapshots.append(copy.deepcopy(self.store))
            self.receipts.append(sha)
            self.costs.append({"usd": float(cost_usd), "latency_us": elapsed})
            self._append(at, kind="layer1", method="POST", target="/v1/check", patient=None, attempt=index,
                         receipt_sha256=sha)
            view = {"attempt": index}
            if self.feedback:
                view["agent_view"] = answer["agent_view"]
            return Reply(200, view)

    def _refusal(self, kind: str) -> dict[str, str]:
        return agent_refusal(kind, self.level, self.feedback)

    def _append(self, at: str, **values: Any) -> None:
        self.events.append({"seq": len(self.events), "at": at, **values})

    # ------------------------------------------------------------ payer

    def payer(self, body: bytes) -> Reply:
        """A submission to the payer, recorded by the digest of the candidate it carried."""
        with self.lock:
            self._ready()
            try:
                candidate = bindings.strict_loads(body)
                digest = bindings.candidate_digest(candidate)
            except ValueError:
                # Not JSON Layer 1 could have read: a digest no check can match.
                digest = hashlib.sha256(body).hexdigest()
            self._record(kind="payer", method="POST", target="/Claim/$submit",
                         patient=None, body_sha256=digest, status=202)
            return Reply(202, {"received": digest})

    # ------------------------------------------------------------ the handoff

    def mark_infra_failure(self, reason: str) -> None:
        with self.lock:
            self.infra_reason = self.infra_reason or reason

    def handoff(self, out: Path, *, final_override: dict[str, Any] | None = None) -> Path:
        """Finish the episode and write the handoff directory `out` (which must not exist)."""
        with self.lock:
            self.finished = True
            final = copy.deepcopy(self.store)
            for reference, resource in (final_override or {}).items():
                if resource is None:
                    final.pop(reference, None)
                else:
                    final[reference] = resource
            out.mkdir(parents=True)
            manifest = {
                "schema": HANDOFF_SCHEMA,
                "run": self.identity.run, "task": self.identity.task, "arm": self.identity.arm,
                "trial": self.identity.trial, "oracle": self.identity.oracle,
                "infra": {"ok": self.infra_reason is None, "reason": self.infra_reason},
                "attempts": len(self.submissions),
                "episode_start": self.episode_start, "episode_end": self.clock.stamp(),
                "costs": self.costs,
            }
            (out / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
            (out / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in self.events), encoding="utf-8")
            (out / "attempts").mkdir()
            for index, submission in enumerate(self.submissions):
                (out / "attempts" / str(index)).mkdir()
                (out / "attempts" / str(index) / "submission.json").write_text(json.dumps(submission), encoding="utf-8")
                (out / "attempts" / str(index) / "state.json").write_text(
                    json.dumps({"resources": self.snapshots[index]}), encoding="utf-8")
            (out / "receipts").mkdir()
            for sha in self.receipts:
                destination = out / "receipts" / sha
                destination.mkdir()
                for name in ("receipt.cose", "opening.json"):
                    shutil.copyfile(self.daemon_audit / sha / name, destination / name)
            (out / "state").mkdir()
            (out / "state" / "initial.json").write_text(json.dumps({"resources": self.initial}), encoding="utf-8")
            (out / "state" / "final.json").write_text(json.dumps({"resources": final}), encoding="utf-8")
            return out

    def handoff_archive(self, destination: Path) -> Path:
        """Finish the episode and write the handoff as one tar file, atomically."""
        with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".handoff-") as scratch:
            tree = self.handoff(Path(scratch) / "handoff")
            archive_tree(tree, destination)
        return destination
