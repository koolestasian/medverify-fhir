"""Hidden fact graphs, their rendered chart overlays, the episode clock and the eval upload path."""

from __future__ import annotations

import base64
import dataclasses
import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from eval import factgraph
from eval.clock import EpisodeClock, Stopwatch, parse_instant
from eval.factgraph import SCENARIOS, generate, load
from eval.render_fhir import SITE_PHRASE, build_episode, note_text

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import seed_hapi
from sandbox_common import SandboxError

EPISODE = "2026-11-02T17:00:00Z"
CASES = [(seed, scenario) for scenario in SCENARIOS for seed in (3, 17, 2026)]


def references(node: Any) -> list[str]:
    found = []
    if isinstance(node, dict):
        if isinstance(node.get("reference"), str):
            found.append(node["reference"])
        for value in node.values():
            found.extend(references(value))
    elif isinstance(node, list):
        for value in node:
            found.extend(references(value))
    return found


@pytest.mark.parametrize(("seed", "scenario"), CASES)
def test_generation_is_byte_identical_for_the_same_inputs(seed: int, scenario: str) -> None:
    first = build_episode(seed, EPISODE, scenario=scenario)
    second = build_episode(seed, EPISODE, scenario=scenario)
    assert first.graph.canonical() == second.graph.canonical()
    assert first.overlay_digest() == second.overlay_digest()
    assert load(first.graph.canonical()) == first.graph


def test_generation_does_not_depend_on_the_interpreter_process() -> None:
    code = (
        "from eval.render_fhir import build_episode\n"
        "e = build_episode(17, '2026-11-02T17:00:00Z', scenario='lumbar_esi')\n"
        "print(e.graph.digest(), e.overlay_digest())\n"
    )
    outputs = set()
    for hash_seed in ("0", "1", "4242"):
        env = {**os.environ, "PYTHONHASHSEED": hash_seed, "PYTHONPATH": str(ROOT)}
        result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True,
                                check=True)
        outputs.add(result.stdout.strip())
    episode = build_episode(17, EPISODE, scenario="lumbar_esi")
    assert outputs == {f"{episode.graph.digest()} {episode.overlay_digest()}"}


def test_seed_episode_and_patient_each_change_the_graph() -> None:
    base = build_episode(5, EPISODE, scenario="lumbar_esi")
    assert build_episode(6, EPISODE, scenario="lumbar_esi").graph.digest() != base.graph.digest()
    assert build_episode(5, "2026-11-03T17:00:00Z", scenario="lumbar_esi").graph.digest() != base.graph.digest()
    other = dataclasses.replace(base.graph.patient, id="mv-pt-000000000000", given="Ada")
    assert build_episode(5, EPISODE, scenario="lumbar_esi", patient=other).graph.digest() != base.graph.digest()


@pytest.mark.parametrize(("seed", "scenario"), CASES)
def test_facts_have_stable_ids_units_dates_and_provenance(seed: int, scenario: str) -> None:
    episode = build_episode(seed, EPISODE, scenario=scenario)
    graph = episode.graph
    episode_day = parse_instant(EPISODE).date()
    ids = [fact.id for fact in graph.facts]
    assert len(ids) == len(set(ids))
    assert ids == [factgraph.stable_id("F", seed, scenario, fact.key) for fact in graph.facts]
    for fact in graph.facts:
        assert dt.date.fromisoformat(fact.date) <= episode_day
        if isinstance(fact.value, int) and not isinstance(fact.value, bool):
            assert fact.unit is not None, fact.key
        assert fact.provenance, fact.key
        for span in fact.provenance:
            text = note_text(episode.bundle, span.document)[span.start : span.end]
            assert text and text == text.strip()
            if fact.unit == "wk" and isinstance(fact.value, int):
                # Durations are written in weeks or in days.
                assert str(fact.value) in text or str(fact.value * 7) in text or "not" in text.lower() \
                    or "no " in text.lower(), (fact.key, text)
            elif isinstance(fact.value, int) and not isinstance(fact.value, bool):
                assert str(fact.value) in text, (fact.key, text)
    edge_ids = {e.source for e in graph.edges} | {e.target for e in graph.edges}
    assert edge_ids <= set(ids)


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_distractors_are_dated_before_the_episode_and_not_current(scenario: str) -> None:
    graph = build_episode(9, EPISODE, scenario=scenario).graph
    stale = [fact for fact in graph.facts if not fact.current]
    assert len(stale) >= 2
    for fact in stale:
        assert fact.required is False and fact.eligibility is None
        assert dt.date.fromisoformat(fact.date) < parse_instant(EPISODE).date() - dt.timedelta(days=300)


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_paraphrases_vary_across_seeds(scenario: str) -> None:
    statements = set()
    for seed in range(12):
        episode = build_episode(seed, EPISODE, scenario=scenario)
        span = episode.graph.fact("conservative_therapy").provenance[0]
        statement = note_text(episode.bundle, span.document)[span.start : span.end]
        statements.add(statement.split(" ")[0])
    assert len(statements) >= 2


@pytest.mark.parametrize(("seed", "scenario"), CASES)
def test_overlay_references_resolve_inside_the_bundle(seed: int, scenario: str) -> None:
    episode = build_episode(seed, EPISODE, scenario=scenario)
    full_urls = {entry["fullUrl"] for entry in episode.bundle["entry"]}
    for reference in references(episode.bundle):
        assert reference in full_urls, reference
    kinds = {entry["resource"]["resourceType"] for entry in episode.bundle["entry"]}
    assert {"Patient", "Practitioner", "DocumentReference", "ImagingStudy", "Observation", "Condition"} <= kinds
    prior = [e["resource"] for e in episode.bundle["entry"]
             if e["resource"]["resourceType"] == "Observation"
             and e["resource"]["effectiveDateTime"] < "2026-01-01"]
    if scenario == "lumbar_esi":
        assert prior, "a dated prior observation is rendered"


def test_existing_patients_are_referenced_literally() -> None:
    episode = build_episode(4, EPISODE, scenario="knee_arthroscopy", include_patient=False)
    kinds = [entry["resource"]["resourceType"] for entry in episode.bundle["entry"]]
    assert "Patient" not in kinds
    assert f"Patient/{episode.graph.patient.id}" in references(episode.bundle)


@pytest.mark.parametrize(("seed", "scenario"), CASES)
def test_nothing_hidden_is_rendered(seed: int, scenario: str) -> None:
    episode = build_episode(seed, EPISODE, scenario=scenario)
    graph = episode.graph
    visible = json.dumps(episode.bundle)
    texts = " ".join(note_text(episode.bundle, d) for d in graph.documents)
    for fact in graph.facts:
        assert fact.id not in visible
    for line in graph.expectations.lines:
        assert line.code not in visible and line.code not in texts
    for marker in ("eligibility", "required", "expectations", "factgraph", graph.digest()):
        assert marker not in visible
    for npi in (p.npi for p in graph.practitioners):
        assert npi.startswith("9")


@pytest.mark.parametrize(("seed", "scenario"), CASES)
def test_the_plan_states_site_and_date(seed: int, scenario: str) -> None:
    """Regression (audit 2, P0-1): the chart never stated the planned site of service or date,
    so nothing tied a claim's site and date to the episode. The progress note's plan line states
    both, in words, and never the procedure code."""
    episode = build_episode(seed, EPISODE, scenario=scenario)
    graph = episode.graph
    expectations = graph.expectations
    texts = {document: note_text(episode.bundle, document) for document in graph.documents}
    plans = [line for text in texts.values() for line in text.splitlines() if line.startswith("Plan: ")]
    assert len(plans) == 1, plans
    [plan] = plans
    assert plan.endswith(f", scheduled for {expectations.service_date} {SITE_PHRASE[expectations.site]}."), plan
    assert ("epidural" in plan) == (scenario == "lumbar_esi") and ("meniscectomy" in plan) == (scenario != "lumbar_esi")
    for site, phrase in SITE_PHRASE.items():
        assert (phrase in " ".join(texts.values())) == (site == expectations.site)
    assert all(line.code not in plan for line in expectations.lines)
    # Each fact's statement is unchanged: the plan text sits outside every span.
    for fact in graph.facts:
        for span in fact.provenance:
            stated = texts[span.document][span.start : span.end]
            assert expectations.service_date not in stated and "scheduled for" not in stated, (fact.key, stated)


def test_loading_refuses_non_canonical_or_foreign_documents() -> None:
    graph = build_episode(3, EPISODE, scenario="lumbar_esi").graph
    pretty = json.dumps(graph.to_json(), indent=1).encode()
    with pytest.raises(ValueError, match="canonical"):
        load(pretty)
    raw = graph.to_json()
    raw["schema"] = "other"
    with pytest.raises(ValueError, match="not a MedVerify fact graph"):
        load(json.dumps(raw))


def test_generate_refuses_unknown_scenarios_and_non_utc_instants() -> None:
    with pytest.raises(ValueError):
        generate(1, EPISODE, scenario="cataract")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="UTC"):
        generate(1, "2026-11-02T09:00:00-08:00")


def test_episode_clock_is_deterministic_and_separate_from_latency() -> None:
    clock = EpisodeClock.at(EPISODE)
    assert clock.stamp() == EPISODE
    assert clock.advance(90).isoformat() == "2026-11-02T17:01:30+00:00"
    assert clock.today() == dt.date(2026, 11, 2)
    with pytest.raises(ValueError):
        clock.advance(-1)
    with pytest.raises(ValueError):
        EpisodeClock(dt.datetime(2026, 11, 2, 17, 0))
    watch = Stopwatch()
    assert watch.elapsed_us() >= 0
    assert clock.stamp() == "2026-11-02T17:01:30Z"


# ---------------------------------------------------------------- eval upload path


def synthea_bundles() -> list[dict[str, Any]]:
    patient = {"resourceType": "Patient", "id": "syn-1", "address": [{"state": "Washington"}]}
    note = {"resourceType": "DocumentReference", "id": "syn-note", "subject": {"reference": "urn:uuid:p1"},
            "content": [{"attachment": {"data": "U3ludGhlYQ=="}}]}
    return [
        {"resourceType": "Bundle", "entry": [{"fullUrl": "urn:uuid:o1",
                                              "resource": {"resourceType": "Organization", "id": "org-1"}}]},
        {"resourceType": "Bundle", "entry": [{"fullUrl": "urn:uuid:pr1",
                                              "resource": {"resourceType": "Practitioner", "id": "prac-1"}}]},
        {"resourceType": "Bundle", "entry": [{"fullUrl": "urn:uuid:p1", "resource": patient},
                                             {"fullUrl": "urn:uuid:n1", "resource": note}]},
    ]


def test_overlay_chart_survives_scrubbing_and_reference_rewriting() -> None:
    episode = build_episode(21, EPISODE, scenario="lumbar_esi")
    transactions, scrubber, unresolved = seed_hapi.prepare(synthea_bundles(), 1, "Washington", [episode.bundle])
    entries = [entry for t in transactions for entry in t["entry"]]
    kinds = [entry["resource"]["resourceType"] for entry in entries]
    # Synthea's own note is dropped; the overlay's notes and imaging study are kept.
    assert "syn-note" not in {entry["resource"]["id"] for entry in entries}
    assert scrubber.stats["dropped_DocumentReference"] == 1
    assert kinds.count("DocumentReference") == 3 and kinds.count("ImagingStudy") == 1
    overlay_ids = {e["resource"]["id"] for e in episode.bundle["entry"]}
    for entry in entries:
        for reference in references(entry["resource"]):
            assert not reference.startswith("urn:uuid:"), reference
    assert not unresolved
    texts = {}
    for entry in entries:
        resource = entry["resource"]
        if resource["id"] in overlay_ids and resource["resourceType"] == "DocumentReference":
            assert entry["request"] == {"method": "PUT", "url": f"DocumentReference/{resource['id']}"}
            texts[f"DocumentReference/{resource['id']}"] = base64.b64decode(
                resource["content"][0]["attachment"]["data"]).decode()
    for fact in episode.graph.facts:
        for span in fact.provenance:
            assert texts[span.document][span.start : span.end] == note_text(episode.bundle, span.document)[
                span.start : span.end]


def test_untagged_overlay_content_is_refused() -> None:
    episode = build_episode(21, EPISODE, scenario="lumbar_esi")
    del episode.bundle["entry"][0]["resource"]["meta"]
    with pytest.raises(SandboxError, match="overlay tag"):
        seed_hapi.prepare(synthea_bundles(), 1, "Washington", [episode.bundle])


def test_overlay_patients_count_toward_the_expected_population() -> None:
    episode = build_episode(21, EPISODE, scenario="knee_arthroscopy")
    assert seed_hapi.overlay_patients([episode.bundle]) == 1
    without = build_episode(21, EPISODE, scenario="knee_arthroscopy", include_patient=False)
    assert seed_hapi.overlay_patients([without.bundle]) == 0
