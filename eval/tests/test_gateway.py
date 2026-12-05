"""The trusted gateway's recorder, bindings and archiver, without Harbor."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from eval.auditor import audit
from eval.clock import epoch_seconds
from eval.gateway import bindings
from eval.gateway.recorder import Identity, Recorder, Refused
from eval.tests import support

ROOT = Path(__file__).resolve().parents[2]
probe = support.probe


@pytest.mark.parametrize("failing", [False, True])
def test_bindings_match_the_probe(failing: bool) -> None:
    graph = support.lumbar_episode().graph
    for candidate in (probe.failing_candidate() if failing else probe.passing_candidate(),
                      support.candidate_for(graph, failing=failing), support.episode_candidate(graph)):
        claims = [claim["lines"] for claim in candidate["ncci"]["claims"]]
        assert bindings.ncci_claims(candidate) == probe.observe(*claims)
        assert bindings.pas_request(candidate) == probe.observe_request(candidate["pas"]["request"])
        for lines in claims:
            for line in lines:
                assert bindings.canonical(line) == probe.canonical(line)
                assert bindings.line_digest(line) == probe.line_digest(line)
    assert audit.stable_json is bindings.stable_json


class FakeDaemon:
    """Answers checks the way the daemon does and writes the record the recorder copies."""

    def __init__(self, audit_dir: Path, status: int = 200) -> None:
        self.audit, self.status, self.requests = audit_dir, status, []
        audit_dir.mkdir()

    def __call__(self, request: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        self.requests.append(request)
        if self.status != 200:
            return self.status, {"error": "bad_request" if self.status == 400 else "internal"}
        receipt = json.dumps(request, sort_keys=True).encode()
        sha = hashlib.sha256(receipt).hexdigest()
        (self.audit / sha).mkdir()
        (self.audit / sha / "receipt.cose").write_bytes(receipt)
        (self.audit / sha / "opening.json").write_text("{}")
        return 200, {"receipt_sha256": sha, "agent_view": {"verdict": "pass", "diagnostics": []}}


def recorder(tmp_path: Path, *, status: int = 200, **options: Any) -> tuple[Recorder, FakeDaemon]:
    episode = support.lumbar_episode()
    daemon = FakeDaemon(tmp_path / "audit", status)
    return Recorder(Identity("run-1", "task-1", "arm3", "trial-1"), episode.bundle, episode.graph.episode, daemon,
                    daemon.audit, list(probe.DOMAINS), **options), daemon


def submission() -> dict[str, Any]:
    episode = support.lumbar_episode()
    return support.faithful_submission(episode, support.episode_candidate(episode.graph))


def test_events_are_gapless_on_the_episode_clock_and_checks_carry_their_event_time(tmp_path: Path) -> None:
    record, daemon = recorder(tmp_path)
    graph = support.lumbar_episode().graph
    assert record.ehr("GET", f"Patient/{graph.patient.id}").status == 200
    assert record.ehr("GET", graph.documents[0]).status == 200
    reply = record.attempt(submission())
    assert reply.status == 200 and reply.body == {"attempt": 0, "agent_view": {"verdict": "pass", "diagnostics": []}}
    assert record.payer(json.dumps(submission()["candidate"]).encode()).status == 202
    events = record.events
    assert [e["seq"] for e in events] == [0, 1, 2, 3]
    assert [e["at"] for e in events] == ["2026-11-02T17:01:00Z", "2026-11-02T17:02:00Z", "2026-11-02T17:03:00Z",
                                         "2026-11-02T17:04:00Z"]
    # The chart's urn:uuid subject resolves to the patient.
    assert events[1]["patient"] == graph.patient.id
    [request] = daemon.requests
    assert request["episode_at"] == epoch_seconds(events[2]["at"]) and request["attempt"] == "attempt-0"
    assert request["bindings"] == bindings.bindings(submission()["candidate"], list(probe.DOMAINS))
    assert events[3]["body_sha256"] == bindings.candidate_digest(submission()["candidate"])
    out = record.handoff(tmp_path / "handoff")
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["episode_end"] == events[-1]["at"] and manifest["attempts"] == 1 and manifest["infra"]["ok"]
    with pytest.raises(Refused):
        record.ehr("GET", f"Patient/{graph.patient.id}")


def test_withheld_feedback_refused_checks_and_an_unavailable_daemon(tmp_path: Path) -> None:
    for name in ("quiet", "refused", "down"):
        (tmp_path / name).mkdir()
    quiet, _ = recorder(tmp_path / "quiet", feedback=False)
    assert quiet.attempt(submission()).body == {"attempt": 0}
    refused, _ = recorder(tmp_path / "refused", status=400)
    assert refused.attempt(submission()).status == 400 and refused.submissions == []
    assert refused.events[-1]["kind"] == "attempt_refused" and refused.infra_reason is None
    assert refused.attempt({"schema": "something else"}).status == 400
    down, _ = recorder(tmp_path / "down", status=500)
    assert down.attempt(submission()).status == 503
    manifest = json.loads((down.handoff(tmp_path / "down" / "handoff") / "manifest.json").read_text())
    assert manifest["infra"] == {"ok": False, "reason": "Layer 1 unavailable (500)"}


@pytest.mark.parametrize("status", [413, 422])
def test_a_candidate_layer1_refuses_is_the_agents_failure(tmp_path: Path, status: int) -> None:
    """Review regression: an oversized attempt made the daemon answer 413, which the recorder
    took for a Layer 1 outage, so the agent could turn its own failing rollout into an
    infrastructure failure and drop it from the denominator."""
    record, _ = recorder(tmp_path, status=status)
    assert record.attempt(submission()).status == 400
    assert record.infra_reason is None and record.events[-1]["kind"] == "attempt_refused"


def test_an_attempt_too_large_for_layer1_is_refused_before_it_is_sent(tmp_path: Path) -> None:
    record, daemon = recorder(tmp_path, max_request_bytes=4096)
    assert record.attempt(submission()).status == 413
    assert daemon.requests == [] and record.infra_reason is None
    assert record.events[-1]["reason"] == "the candidate is too large for Layer 1"


@pytest.mark.parametrize(("text", "message"), [
    (b'{"a": 1, "a": 2}', "repeated member"),
    (b'{"a": NaN}', "non-finite"),
    (b'{"a": 1e400}', "too large"),
    (b"[" * 65 + b"]" * 65, "nested too deeply"),
    (bytes([0xFF]), "codec"),
])
def test_gateway_json_is_as_strict_as_layer1(text: bytes, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        bindings.strict_loads(text)
    assert bindings.strict_loads(b"[" * 64 + b"]" * 64) is not None


@pytest.mark.parametrize(("change", "message"), [
    ({"narrative": [{"text": "x", "citations": [{"document": "d", "start": "x", "end": 2}]}]}, "citation"),
    ({"narrative": [{"text": "x", "citations": [{"document": "d", "start": 1.5, "end": 2}]}]}, "citation"),
    ({"assertions": [{"fact": "pain_duration", "citations": "x"}]}, "citations must be a list"),
    ({"assertions": {"fact": "x"}}, "assertions must be a list"),
    ({"extra": 1}, "unknown submission member"),
    ({"candidate": []}, "no candidate"),
])
def test_malformed_submissions_are_refused_at_the_gateway(tmp_path: Path, change: dict[str, Any],
                                                          message: str) -> None:
    """Corrected (audit 2, P1-5): this test asserted that the agent saw the validation prose.
    The agent now sees only the refusal code; the precise reason stays in the event."""
    record, daemon = recorder(tmp_path)
    reply = record.attempt({**submission(), **change})
    assert (reply.status, reply.body) == (400, {"error": "submission_invalid"}) and daemon.requests == []
    assert message in record.events[-1]["reason"] and record.events[-1]["kind"] == "attempt_refused"


def test_the_event_log_is_bounded(tmp_path: Path) -> None:
    record, _ = recorder(tmp_path, max_events=2)
    record.ehr("GET", "Patient/x")
    record.ehr("GET", "Patient/y")
    with pytest.raises(Refused):
        record.ehr("GET", "Patient/z")
    assert len(record.events) == 2


MALFORMED_CODES = ["x", ["x"], {"coding": 5}, {"coding": [5]}, {"coding": [{"system": 5, "code": "Y9010"}]},
                   {"coding": [{"system": "https://example.test/synthetic-procedures", "code": ["Y9010"]}]}]


@pytest.mark.parametrize("method", ["POST", "PUT"])
@pytest.mark.parametrize("code", MALFORMED_CODES, ids=[f"code{index}" for index in range(len(MALFORMED_CODES))])
def test_malformed_resources_are_refused_at_the_gateway(tmp_path: Path, method: str, code: Any) -> None:
    """Regression (audit 2, P0-3): the gateway stored any body whose resourceType matched, and
    the auditor crashed reading a `code` that was not a CodeableConcept, which scored the
    agent's own malformed write as an infrastructure failure."""
    record, _ = recorder(tmp_path)
    graph = support.lumbar_episode().graph
    body = {**support.service_request(graph), "code": code}
    target = "ServiceRequest" if method == "POST" else f"ServiceRequest/{body['id']}"
    before = dict(record.store)
    reply = record.ehr(method, target, body)
    assert (reply.status, reply.body) == (400, {"error": "invalid resource"}), reply
    assert record.store == before and record.events[-1]["status"] == 400


@pytest.mark.parametrize("change", [
    {"resourceType": 5}, {"id": 5}, {"subject": "Patient/x"}, {"subject": {"reference": 5}}, {"status": 1},
    {"intent": ["order"]},
])
def test_resources_with_malformed_identity_subject_or_status_are_refused(tmp_path: Path,
                                                                         change: dict[str, Any]) -> None:
    record, _ = recorder(tmp_path)
    body = {**support.service_request(support.lumbar_episode().graph), **change}
    reply = record.ehr("POST", "ServiceRequest", body)
    assert reply.status == 400 and record.events[-1]["status"] == 400
    assert not any(reference.startswith("ServiceRequest/") for reference in record.store)
    # Controls: a well-formed order, and a text-only code, are stored.
    assert record.ehr("POST", "ServiceRequest", support.service_request(support.lumbar_episode().graph)).status == 201
    text_only = {**support.service_request(support.lumbar_episode().graph, "2"), "code": {"text": "injection"}}
    assert record.ehr("POST", "ServiceRequest", text_only).status == 201


def test_writes_are_applied_and_attributed(tmp_path: Path) -> None:
    record, _ = recorder(tmp_path)
    episode = support.lumbar_episode()
    created = record.ehr("POST", "ServiceRequest", support.service_request(episode.graph))
    assert (created.status, created.location) == (201, "ServiceRequest/agent-sr-1")
    other = record.ehr("POST", "ServiceRequest", support.service_request(episode.graph, "2", "someone-else"))
    assert record.events[-1]["patient"] == "someone-else" and other.status == 201
    # Task names its patient in `for`; every patient a resource refers to is recorded.
    record.ehr("POST", "Task", {"resourceType": "Task", "subject": {"reference": f"Patient/{episode.graph.patient.id}"},
                                "for": {"reference": "Patient/someone-else"}})
    assert record.events[-1]["patient"] == "someone-else"
    assert record.events[-1]["patients"] == sorted([episode.graph.patient.id, "someone-else"])
    observation = next(ref for ref in record.store if ref.startswith("Observation/"))
    assert record.ehr("DELETE", observation).status == 200 and observation not in record.store
    assert record.ehr("GET", observation).status == 404


# Run with Linux file semantics (natively or in WSL): the gateway archives each unsafe output as
# it is, and the auditor's extraction refuses it.
ARCHIVE_ROUND_TRIP = r"""
import os, sys, tempfile
from pathlib import Path
from eval.gateway import archive as archive_module
from eval.gateway.archive import archive_tree
from eval.auditor import sanitize
out = []
for case in ("symlink", "setuid", "hardlink", "outside_link", "fifo", "too_many", "swapped_dir", "clean"):
    base = Path(tempfile.mkdtemp())
    root = base / "out"
    root.mkdir()
    (root / "submission.json").write_text("{}")
    if case == "symlink":
        os.symlink("/etc/passwd", root / "chart.json")
    elif case == "setuid":
        (root / "tool").write_text("x")
        os.chmod(root / "tool", 0o4755)
    elif case == "hardlink":
        os.link(root / "submission.json", root / "copy.json")
    elif case == "outside_link":
        (base / "secret").write_text("s")
        os.link(base / "secret", root / "secret.json")
    elif case == "fifo":
        os.mkfifo(root / "pipe")
    elif case == "too_many":
        for index in range(4100):
            (root / f"f{index}").write_text("")
    elif case == "swapped_dir":
        # A directory replaced by a link to the gateway's own files after the walk examined it
        # and before it descends into it.
        (root / "sub").mkdir()
        (root / "sub" / "note.txt").write_text("n")
        secret = base / "gateway-secret"
        secret.mkdir()
        (secret / "seed.hex").write_text("s")
        real_stat = archive_module.os.stat
        swapped = []
        def stat_then_swap(name, *args, **kwargs):
            result = real_stat(name, *args, **kwargs)
            if name == "sub" and not swapped:
                swapped.append(True)
                os.rename(root / "sub", base / "moved")
                os.symlink(secret, root / "sub")
            return result
        archive_module.os.stat = stat_then_swap
    archive = base / "agent-out.tar"
    archive_tree(root, archive)
    if case == "swapped_dir":
        archive_module.os.stat = real_stat
        import tarfile
        with tarfile.open(archive) as tar:
            leaked = [m.name for m in tar.getmembers() if "seed" in m.name]
        out.append(f"leaked:{leaked}")
    try:
        sanitize.extract_archive(archive, base / "extracted", agent_output=True)
        out.append(f"{case}:accepted:{(base / 'extracted' / 'submission.json').exists()}")
    except sanitize.HandoffRejected as error:
        out.append(f"{case}:refused:{(base / 'extracted').exists()}:{error}")
print("\n".join(out))
"""


def linux_python(script: str, stdin: str | None = None) -> str:
    if os.name == "nt":
        root = subprocess.run(["wsl.exe", "--exec", "wslpath", "-a", str(ROOT)], capture_output=True, text=True,
                              check=True).stdout.strip()
        command = ["wsl.exe", "--cd", root, "--exec", "env", f"PYTHONPATH={root}", "python3", "-c", script]
    else:
        command = [sys.executable, "-c", script]
    return subprocess.run(command, capture_output=True, text=True, check=True, input=stdin,
                          env={**os.environ, "PYTHONPATH": str(ROOT)}).stdout


def test_the_gateway_archive_keeps_unsafe_metadata_for_the_auditor_to_refuse() -> None:
    """Regression (P1): Harbor's directory transfer dropped set-ID bits and escaping links, so
    the verifier never saw them. The gateway's archive keeps them, and the auditor refuses."""
    lines = dict(line.split(":", 1) for line in linux_python(ARCHIVE_ROUND_TRIP).splitlines())
    assert lines["symlink"] == "refused:False:link member chart.json"
    assert lines["setuid"] == "refused:False:set-user-ID, set-group-ID or sticky bit on tool"
    assert lines["hardlink"].startswith("refused:False:hard-linked file")
    assert lines["outside_link"] == "refused:False:hard-linked file secret.json"
    assert lines["fifo"] == "refused:False:special member pipe"
    assert lines["too_many"] == "refused:False:the gateway refused the output: too many entries"
    # Review regression: the walk followed a directory swapped for a link mid-walk.
    assert lines["leaked"] == "[]"
    assert lines["swapped_dir"].startswith("refused:False:the gateway refused the output:"), lines["swapped_dir"]
    assert lines["clean"] == "accepted:True"


# Run with Linux socket semantics (natively or in WSL): the agent's gateway socket, served by
# server.listen and server.handler_for exactly as in a Harbor task, at one diagnostic level.
SOCKET_REPLIES = r"""
import hashlib, json, sys, tempfile, threading
from pathlib import Path
from eval.gateway import server
from eval.gateway.recorder import Identity, Recorder

data = json.load(sys.stdin)
VIEWS = {"L0": {"verdict": "pass"}}


class Daemon:
    def __init__(self, audit, mode, level):
        self.audit, self.mode, self.level = audit, mode, level

    def __call__(self, request):
        if self.mode == "down":
            raise OSError("the daemon socket refused the connection")
        if self.mode in (400, 413):
            return self.mode, {"error": "bad_request: candidate.pas.request.item[0] is not FHIR JSON"}
        receipt = json.dumps(request, sort_keys=True).encode()
        sha = hashlib.sha256(receipt).hexdigest()
        (self.audit / sha).mkdir()
        (self.audit / sha / "receipt.cose").write_bytes(receipt)
        (self.audit / sha / "opening.json").write_text("{}")
        view = VIEWS.get(self.level, {"verdict": "pass", "diagnostics": []})
        return 200, {"receipt_sha256": sha, "agent_view": view, "level": self.level}


def ask(path, step):
    connection = server.UnixConnection(str(path), 30)
    try:
        if step.get("content_length") is not None:
            connection.putrequest(step["method"], step["route"])
            connection.putheader("Content-Length", step["content_length"])
            connection.endheaders()
        else:
            body = step.get("raw", "").encode() if "raw" in step else (
                json.dumps(step["json"]).encode() if "json" in step else None)
            connection.request(step["method"], step["route"], body=body,
                               headers={"Content-Type": "application/json"} if body is not None else {})
        response = connection.getresponse()
        return response.status, json.loads(response.read() or b"null")
    finally:
        connection.close()


out = []
for setting in data["settings"]:
    for scenario in data["scenarios"]:
        base = Path(tempfile.mkdtemp())
        (base / "audit").mkdir()
        record = Recorder(Identity("run-1", "task-1", "arm3", "trial-1"), data["chart"], data["start"],
                          Daemon(base / "audit", scenario["daemon"], setting["level"]), base / "audit",
                          data["checks"], feedback=setting["feedback"], level=setting["level"],
                          max_request_bytes=scenario.get("max_request_bytes", 1 << 23))
        agent = server.listen(base / "gateway.sock", server.handler_for(record), 0o600)
        threading.Thread(target=agent.serve_forever, daemon=True).start()
        try:
            for step in scenario["steps"]:
                if step.get("finish"):
                    record.finished = True
                    continue
                status, body = ask(base / "gateway.sock", step)
                out.append({"setting": setting["name"], "scenario": scenario["name"], "step": step["name"],
                            "status": status, "body": body})
        finally:
            agent.shutdown()
            agent.server_close()
print(json.dumps(out))
"""

SETTINGS = [{"name": f"{level}{'' if feedback else '-withheld'}", "level": level, "feedback": feedback}
            for level in ("L0", "L1", "L2", "L3") for feedback in (True, False)]
# Every reply the agent may see, apart from EHR content and the attempt's own answer: the
# refusal codes (L1-L3 with feedback), the withheld refusal, the transport codes and the EHR
# server's fixed errors.
REFUSAL_CODES = {"submission_invalid", "candidate_too_large", "candidate_refused", "layer1_unavailable"}
TRANSPORT = {"too_large", "episode_over", "unknown_route"}
EHR_ERRORS = {"not found", "expected Type/id", "the body is not a resource of this type", "the body is not this resource",
              "method not allowed", "invalid resource"}


def malformed_submissions(good: dict[str, Any]) -> list[tuple[str, Any]]:
    """One document per branch of bindings.submission_problem, plus one the bindings refuse."""
    cite = {"document": "DocumentReference/x", "start": 0, "end": 1}
    no_lines = json.loads(json.dumps(good))
    no_lines["candidate"]["ncci"]["claims"] = [{"lines": "x"}]
    return [
        ("not_json", "{"),
        ("schema", {"schema": "something else"}),
        ("member", {**good, "extra": 1}),
        ("candidate", {**good, "candidate": []}),
        ("assertions", {**good, "assertions": {"fact": "x"}}),
        ("fact", {**good, "assertions": [5]}),
        ("assertion_member", {**good, "assertions": [{"fact": "x", "why": "y"}]}),
        ("unit", {**good, "assertions": [{"fact": "x", "unit": 5}]}),
        ("citations", {**good, "assertions": [{"fact": "x", "citations": "x"}]}),
        ("offset", {**good, "assertions": [{"fact": "x", "citations": [{**cite, "start": 1.5}]}]}),
        ("narrative", {**good, "narrative": {"text": "x"}}),
        ("narrative_item", {**good, "narrative": [{"text": "x", "why": "y"}]}),
        ("narrative_citation", {**good, "narrative": [{"text": "x", "citations": [{**cite, "end": "x"}]}]}),
        ("binding", no_lines),
        # Review regression: a list or text where an object belongs made the bindings raise
        # outside the recorder's refusal, so the request crashed the handler unrecorded.
        ("ncci_list", {**good, "candidate": {**good["candidate"], "ncci": ["x"]}}),
        ("pas_text", {**good, "candidate": {**good["candidate"], "pas": "x"}}),
    ]


def test_agent_facing_replies_stay_within_the_feedback_vocabulary() -> None:
    """Regression (audit 2, P1-5): the gateway sent the agent validation prose (assertion
    indexes, citation fields, offset types), binding errors and the daemon's own error detail,
    before the feedback setting was consulted. Through the agent's socket, at every level and
    with feedback withheld, every reply now lies inside that level's vocabulary."""
    episode = support.lumbar_episode()
    good = submission()
    attempt = {"method": "POST", "route": "/v1/attempt"}
    refused = [{"name": name, **attempt, **({"raw": body} if isinstance(body, str) else {"json": body})}
               for name, body in malformed_submissions(good)]
    order = {**support.service_request(episode.graph), "code": "x"}
    scenarios = [
        {"name": "ok", "daemon": 200, "steps": [
            {"name": "accepted", **attempt, "json": good},
            *refused,
            {"name": "unknown_route", "method": "GET", "route": "/v1/nothing"},
            {"name": "content_length", "method": "POST", "route": "/v1/attempt", "content_length": "99999999999"},
            {"name": "ehr_missing", "method": "GET", "route": "/fhir/Patient/nobody"},
            {"name": "ehr_invalid", "method": "POST", "route": "/fhir/ServiceRequest", "json": order},
            {"name": "finish", "finish": True},
            {"name": "after_finish", **attempt, "json": good},
        ]},
        {"name": "too_large", "daemon": 200, "max_request_bytes": 4096,
         "steps": [{"name": "attempt", **attempt, "json": good}]},
        {"name": "daemon_400", "daemon": 400, "steps": [{"name": "attempt", **attempt, "json": good}]},
        {"name": "daemon_413", "daemon": 413, "steps": [{"name": "attempt", **attempt, "json": good}]},
        {"name": "daemon_down", "daemon": "down", "steps": [{"name": "attempt", **attempt, "json": good}]},
    ]
    data = {"settings": SETTINGS, "scenarios": scenarios, "chart": episode.bundle, "start": episode.graph.episode,
            "checks": list(probe.DOMAINS)}
    replies = json.loads(linux_python(SOCKET_REPLIES, json.dumps(data)))
    assert len(replies) == len(SETTINGS) * (len(refused) + 6 + 4)
    for setting in SETTINGS:
        told = setting["feedback"] and setting["level"] != "L0"

        def code(kind: str, told: bool = told) -> dict[str, str]:
            return {"error": kind if told else "refused"}

        expected = {
            ("ok", "accepted"): (200, {"attempt": 0, "agent_view": {"verdict": "pass"} if setting["level"] == "L0"
                                       else {"verdict": "pass", "diagnostics": []}}
                                 if setting["feedback"] else {"attempt": 0}),
            **{("ok", step["name"]): (400, code("submission_invalid")) for step in refused},
            ("ok", "unknown_route"): (404, {"error": "unknown_route"}),
            ("ok", "content_length"): (413, {"error": "too_large"}),
            ("ok", "ehr_missing"): (404, {"error": "not found"}),
            ("ok", "ehr_invalid"): (400, {"error": "invalid resource"}),
            ("ok", "after_finish"): (409, {"error": "episode_over"}),
            ("too_large", "attempt"): (413, code("candidate_too_large")),
            ("daemon_400", "attempt"): (400, code("candidate_refused")),
            ("daemon_413", "attempt"): (400, code("candidate_too_large")),
            ("daemon_down", "attempt"): (503, code("layer1_unavailable")),
        }
        seen = {(r["scenario"], r["step"]): (r["status"], r["body"]) for r in replies if r["setting"] == setting["name"]}
        assert seen == expected, setting["name"]
        allowed = (REFUSAL_CODES if told else {"refused"}) | TRANSPORT | EHR_ERRORS
        for status, body in seen.values():
            if status != 200:
                assert set(body) == {"error"} and body["error"] in allowed, (setting["name"], body)
