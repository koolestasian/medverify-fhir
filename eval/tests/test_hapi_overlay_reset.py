"""Evaluation chart overlays in a real HAPI server, and restores of the seeded snapshot.

Needs the disposable sandbox from `scripts/prepare_eval.py auditor`; without Docker the
fixtures fail rather than skip.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from eval import sandbox
from eval.factgraph import FactGraph, load
from eval.render_fhir import document_text

ROOT = Path(__file__).resolve().parents[2]
AUDITOR = ROOT / ".cache" / "eval" / "auditor"
PLANTED = "urn:medverify:eval:reset-check"


def http(method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
    url = f"{sandbox.HAPI_BASE}/{path}"
    assert url.startswith("http://127.0.0.1:")
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method,
                                     headers={"Accept": "application/fhir+json",
                                              "Content-Type": "application/fhir+json"})
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as error:
        return error.code, None


@pytest.fixture(scope="module")
def seeded() -> tuple[dict[str, Any], list[tuple[FactGraph, dict[str, Any]]]]:
    overlays = sorted((AUDITOR / "overlays").glob("*.json"))
    assert overlays, "run: uv run --locked python scripts/prepare_eval.py auditor"
    record = sandbox.provision(overlays)
    episodes = [(load((AUDITOR / "graphs" / path.name).read_bytes()), json.loads(path.read_text()))
                for path in overlays]
    return record, episodes


def literal(reference: str, bundle: dict[str, Any]) -> str:
    for entry in bundle["entry"]:
        if entry["fullUrl"] == reference:
            return f"{entry['resource']['resourceType']}/{entry['resource']['id']}"
    return reference


def references(node: Any) -> list[str]:
    if isinstance(node, dict):
        found = [node["reference"]] if isinstance(node.get("reference"), str) else []
        return found + [r for value in node.values() for r in references(value)]
    if isinstance(node, list):
        return [r for value in node for r in references(value)]
    return []


def test_the_seed_record_names_exactly_these_overlays(seeded: Any) -> None:
    record, _ = seeded
    overlays = sorted((AUDITOR / "overlays").glob("*.json"))
    assert record["overlays"] == sandbox.overlay_digests(overlays)
    assert {"DocumentReference", "ImagingStudy"} <= set(record["resource_types"])
    assert record["patients"] == sandbox.SYNTHEA_PATIENTS + len(overlays)


def test_overlay_resources_read_back_from_hapi_with_their_spans(seeded: Any) -> None:
    _, episodes = seeded
    for graph, bundle in episodes:
        for entry in bundle["entry"]:
            resource = entry["resource"]
            status, served = http("GET", f"{resource['resourceType']}/{resource['id']}")
            assert status == 200, resource["id"]
            if resource["resourceType"] == "DocumentReference":
                assert document_text(served) == document_text(resource)
            if resource["resourceType"] == "ImagingStudy":
                assert (served["started"][:10], served["modality"], served["description"]) == (
                    resource["started"][:10], resource["modality"], resource["description"])
            # Internal urn:uuid references were rewritten to literal ones, and every one resolves.
            served_refs = references({k: v for k, v in served.items() if k != "meta"})
            assert sorted(served_refs) == sorted(literal(r, bundle) for r in references(resource))
            for reference in served_refs:
                assert http("GET", reference)[0] == 200, reference
        for fact in graph.facts:
            for span in fact.provenance:
                status, document = http("GET", span.document)
                assert status == 200
                assert document_text(document)[span.start : span.end]


def plant(graph: FactGraph, bundle: dict[str, Any], cycle: int) -> dict[str, str]:
    status, created = http("POST", "Patient", {"resourceType": "Patient",
                                                "identifier": [{"system": PLANTED, "value": f"cycle-{cycle}"}]})
    assert status == 201
    document = graph.documents[0]
    status, note = http("GET", document)
    note["content"][0]["attachment"]["data"] = "UGxhbnRlZCBlZGl0Lg=="
    assert http("PUT", document, note)[0] == 200
    observation = next(f"Observation/{e['resource']['id']}" for e in bundle["entry"]
                       if e["resource"]["resourceType"] == "Observation")
    assert http("DELETE", observation)[0] in (200, 204)
    return {"patient": f"Patient/{created['id']}", "document": document, "observation": observation}


def test_two_restores_return_to_the_seeded_fingerprint(seeded: Any) -> None:
    record, episodes = seeded
    types = record["resource_types"]
    graph, bundle = episodes[0]
    timings = []
    for cycle in (1, 2):
        planted = plant(graph, bundle, cycle)
        assert sandbox.fingerprint(types)[0] != record["fingerprint"]
        seconds = sandbox.reset()
        digest, counts = sandbox.fingerprint(types)
        assert digest == record["fingerprint"], f"cycle {cycle}"
        assert counts == record["counts"]
        assert http("GET", planted["patient"])[0] in (404, 410)
        status, note = http("GET", planted["document"])
        assert status == 200 and document_text(note) == document_text(
            next(e["resource"] for e in bundle["entry"]
                 if f"DocumentReference/{e['resource']['id']}" == planted["document"]))
        assert http("GET", planted["observation"])[0] == 200
        timings.append(round(seconds, 1))
    print(f"restore seconds per cycle: {timings}")


def test_provisioning_fetches_the_pinned_upstreams_before_starting_anything(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Regression (P1): from a fresh checkout `prepare_eval.py auditor` started Compose before
    the ignored sandbox/vendor/ upstreams existed. The locked fetch must come first, and a
    failed fetch must stop provisioning."""
    calls: list[tuple[str, ...]] = []

    class Done:
        def __init__(self, code: int) -> None:
            self.returncode, self.stderr = code, "fetch refused"

    def run(argv: list[str], **_: Any) -> Done:
        calls.append(("run", *map(str, argv[1:])))
        return Done(fetch_code)

    def compose(*args: str, **_: Any) -> None:
        calls.append(("compose", *args))
        raise sandbox.SandboxUnavailable("stop here")

    monkeypatch.setattr(sandbox.subprocess, "run", run)
    monkeypatch.setattr(sandbox, "compose", compose)
    fetch_code = 0
    with pytest.raises(sandbox.SandboxUnavailable, match="stop here"):
        sandbox.provision([])
    assert calls[0] == ("run", "scripts/fetch_sandbox.py", "--locked")
    assert calls[1][:2] == ("compose", "up")
    calls.clear()
    fetch_code = 1
    with pytest.raises(sandbox.SandboxUnavailable, match="fetching the pinned sandbox upstreams failed"):
        sandbox.provision([])
    assert calls == [("run", "scripts/fetch_sandbox.py", "--locked")]
