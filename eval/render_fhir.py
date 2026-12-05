"""Render a fact graph into the visible FHIR R4 chart overlay.

Every current fact and every distractor is written into plain-text clinical notes carried by
DocumentReference resources, in one of several paraphrases chosen from the seed, and the
character span of each statement is recorded in the graph. The imaging study behind the
radiology report is an ImagingStudy, measurements are also dated Observations (including a stale
prior value), and diagnoses are Conditions. The progress note's plan line names the procedure in
words, the planned site of service and the scheduled date, which a claim must carry. Nothing
hidden is rendered: the procedure code, the expected outcome and the fact IDs stay in the graph.

The overlay is a transaction Bundle whose internal references are urn:uuid full URLs, so the
eval upload in scripts/seed_hapi.py rewrites them to literal references exactly as it does for
Synthea bundles. Output depends only on the graph, so the same inputs give the same bytes.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import random
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from eval.clock import parse_instant
from eval.factgraph import (
    ICD10CM,
    NPI,
    SCENARIOS,
    Fact,
    FactGraph,
    Patient,
    Span,
    canonical_json,
    generate,
    stable_id,
)

JSONObject = dict[str, Any]
LOINC = "http://loinc.org"
LOCAL_OBSERVATION = "urn:medverify:eval:observation"
MEMBER = "urn:medverify:eval:member"
OVERLAY_TAG = {"system": "urn:medverify:eval:overlay", "code": "chart-overlay"}
DICOM = "http://dicom.nema.org/resources/ontology/DCM"
NOTE_CATEGORY = "http://hl7.org/fhir/us/core/CodeSystem/us-core-documentreference-category"
CONDITION_CATEGORY = "http://terminology.hl7.org/CodeSystem/condition-category"
OBSERVATION_CATEGORY = "http://terminology.hl7.org/CodeSystem/observation-category"
UUID_NAMESPACE = uuid.UUID("6f1c0d8e-4a47-5b7e-9d2f-3c0a8e5b1d20")


@dataclass(frozen=True)
class Episode:
    graph: FactGraph
    bundle: JSONObject

    def overlay_digest(self) -> str:
        return hashlib.sha256(canonical_json(self.bundle)).hexdigest()


DIAGNOSIS_TEXT = {
    "M54.16": "lumbar radiculopathy",
    "M54.17": "lumbosacral radiculopathy",
    "M51.16": "lumbar disc disorder with radiculopathy",
    "M51.17": "lumbosacral disc disorder with radiculopathy",
    "M23.221": "old tear of the posterior horn of the right medial meniscus",
    "M23.222": "old tear of the posterior horn of the left medial meniscus",
}

Phrase = Callable[[Fact], str]


def _weeks(fact: Fact) -> int:
    return int(fact.value)


# Paraphrases per fact key. Each returns the exact statement of the fact; the surrounding
# sentence frames come from the note writer.
PHRASES: dict[str, tuple[Phrase, ...]] = {
    "pain_duration": (
        lambda f: f"low back pain radiating into the leg for {_weeks(f)} weeks",
        lambda f: f"about {_weeks(f)} weeks of back pain that travels down the leg",
        lambda f: f"leg-dominant back pain that started {_weeks(f) * 7} days ago",
    ),
    "indication": (
        lambda f: "pain follows a dermatomal pattern with a positive straight leg raise",
        lambda f: "radicular symptoms with reproduction on straight leg raise",
    ),
    "conservative_therapy": (
        lambda f: (f"completed {_weeks(f)} weeks of supervised physical therapy without lasting relief"
                   if _weeks(f) else "has not started physical therapy"),
        lambda f: (f"attended physical therapy for {_weeks(f)} weeks with little improvement"
                   if _weeks(f) else "no physical therapy has been tried yet"),
    ),
    "nsaid_trial": (
        lambda f: f"took scheduled naproxen for {_weeks(f)} weeks",
        lambda f: f"a {_weeks(f)}-week course of an anti-inflammatory did not control the pain",
    ),
    "imaging_finding": (
        lambda f: f"MRI shows {f.value}",
        lambda f: f"magnetic resonance imaging demonstrates {f.value}",
    ),
    "functional_baseline": (
        lambda f: f"Oswestry Disability Index {f.value}%",
        lambda f: f"baseline disability index of {f.value} percent",
    ),
    "pain_score": (
        lambda f: f"rates the pain {f.value} out of 10",
        lambda f: f"current pain {f.value}/10 on the numeric scale",
    ),
    "diagnosis_primary": (
        lambda f: f"assessment: {DIAGNOSIS_TEXT[str(f.value)]} ({f.value})",
        lambda f: f"impression is {DIAGNOSIS_TEXT[str(f.value)]}, coded {f.value}",
    ),
    "hypertension": (lambda f: "essential hypertension, controlled on lisinopril",),
    "coverage": (
        lambda f: "insurance is Original Medicare Part B",
        lambda f: "covered by traditional Medicare with Part B",
    ),
    "diabetes": (lambda f: "type 2 diabetes managed with metformin",),
    "laterality": (lambda f: f"symptoms are on the {f.value} side", lambda f: f"the {f.value} side is affected"),
    "spinal_level": (lambda f: f"targeting the {f.value} level", lambda f: f"at {f.value}"),
    "prior_neck_therapy": (
        lambda f: f"a separate neck pain episode in {f.date[:4]} resolved after {_weeks(f)} weeks of physical therapy",
    ),
    "stale_pain_score": (lambda f: f"in {f.date[:4]} the back pain was rated {f.value} out of 10",),
    "family_fusion": (lambda f: f"family history: {f.value}",),
    "mechanical_symptoms": (
        lambda f: ("reports catching and locking of the knee" if f.value
                   else "denies catching or locking of the knee"),
        lambda f: ("intermittent mechanical locking episodes" if f.value
                   else "no mechanical symptoms such as locking"),
    ),
    "osteoarthritis_grade": (
        lambda f: f"Kellgren-Lawrence grade {f.value} degenerative change",
        lambda f: f"osteoarthritis graded {f.value} on the Kellgren-Lawrence scale",
    ),
    "body_mass_index": (lambda f: f"BMI {f.value} kg/m2", lambda f: f"body mass index of {f.value}"),
    "contralateral_injection": (lambda f: f"{f.value} in {f.date[:4]}",),
    "stale_knee_imaging": (lambda f: f"{f.value} from {f.date[:4]}",),
}

# Which note states each fact. Facts listed under two notes are stated twice.
NOTES: dict[str, dict[str, tuple[str, ...]]] = {
    "lumbar_esi": {
        "progress": ("pain_duration", "indication", "laterality", "nsaid_trial", "conservative_therapy", "pain_score",
                     "functional_baseline", "hypertension", "coverage", "prior_neck_therapy", "stale_pain_score",
                     "family_fusion", "diagnosis_primary", "spinal_level"),
        "therapy": ("conservative_therapy",),
        "radiology": ("imaging_finding",),
    },
    "knee_arthroscopy": {
        "progress": ("mechanical_symptoms", "laterality", "conservative_therapy", "coverage", "body_mass_index",
                     "diabetes",
                     "contralateral_injection", "stale_knee_imaging", "diagnosis_primary"),
        "therapy": ("conservative_therapy",),
        "radiology": ("imaging_finding", "osteoarthritis_grade"),
    },
}
NOTE_TITLES = {
    "progress": ("11506-3", "Progress note"),
    "therapy": ("11506-3", "Physical therapy progress note"),
    "radiology": ("18748-4", "Diagnostic imaging report"),
}
STUDY_DESCRIPTION = {"lumbar_esi": "MRI lumbar spine without contrast", "knee_arthroscopy": "MRI knee without contrast"}
# The fixed phrase for each planned site of service (eval.factgraph's `site` values).
SITE_PHRASE = {
    "office": "in the physician's office",
    "asc": "at the ambulatory surgery center",
    "hospital_outpatient": "in the hospital outpatient department",
}


def plan_schedule(graph: FactGraph) -> str:
    """Where and when the planned procedure is scheduled, as the plan line states it."""
    expectations = graph.expectations
    return f"scheduled for {expectations.service_date} {SITE_PHRASE[expectations.site]}"


def _rng(graph: FactGraph, purpose: str) -> random.Random:
    digest = hashlib.sha256(f"medverify-render:{graph.seed}:{graph.scenario}:{graph.episode}:{purpose}".encode())
    return random.Random(int.from_bytes(digest.digest(), "big"))


def _full_url(resource_type: str, identity: str) -> str:
    return f"urn:uuid:{uuid.uuid5(UUID_NAMESPACE, f'{resource_type}/{identity}')}"


class _Note:
    def __init__(self) -> None:
        self.text = ""
        self.spans: list[tuple[str, int, int]] = []

    def plain(self, text: str) -> None:
        self.text += text

    def state(self, fact: Fact, phrase: str) -> None:
        start = len(self.text)
        self.text += phrase
        self.spans.append((fact.id, start, len(self.text)))


def _compose(graph: FactGraph, name: str, keys: tuple[str, ...]) -> _Note:
    rng = _rng(graph, f"note:{name}")
    facts = {fact.key: fact for fact in graph.facts}
    note = _Note()
    patient = graph.patient
    note.plain(f"{NOTE_TITLES[name][1]} for {patient.given} {patient.family}, born {patient.birth_date}.\n")
    order = list(keys)
    # Shuffle the narrative order but keep the assessment last, as notes are written.
    body = [k for k in order if k != "diagnosis_primary"]
    rng.shuffle(body)
    if "diagnosis_primary" in order:
        body.append("diagnosis_primary")
    for key in body:
        fact = facts[key]
        phrases = PHRASES[key]
        phrase = phrases[rng.randrange(len(phrases))](fact)
        if key == "spinal_level":
            note.plain("Plan: transforaminal epidural injection ")
            note.state(fact, phrase)
            note.plain(f", {plan_schedule(graph)}")
        else:
            note.state(fact, phrase[0].upper() + phrase[1:])
        note.plain(".\n")
    # The knee note's plan follows the assessment. It draws nothing from the generator, so every
    # other choice, and every span before it, is the same as without it.
    if name == "progress" and graph.scenario == "knee_arthroscopy":
        note.plain(f"Plan: arthroscopic partial medial meniscectomy, {plan_schedule(graph)}.\n")
    return note


def _patient_resource(patient: Patient) -> JSONObject:
    return {
        "resourceType": "Patient",
        "id": patient.id,
        "meta": {"tag": [OVERLAY_TAG]},
        "identifier": [{"system": MEMBER, "value": patient.id}],
        "name": [{"family": patient.family, "given": [patient.given]}],
        "gender": patient.gender,
        "birthDate": patient.birth_date,
        "address": [{"state": patient.state, "country": "US"}],
    }


def build_episode(
    seed: int,
    episode: str,
    *,
    patient: Patient | None = None,
    include_patient: bool = True,
    scenario: str | None = None,
) -> Episode:
    """Generate G_i, render its chart and return both, the graph carrying the spans."""
    if scenario is not None and scenario not in SCENARIOS:
        raise ValueError(f"unknown scenario {scenario!r}")
    graph = generate(seed, episode, patient=patient, scenario=scenario if scenario else None)
    return render(graph, include_patient=include_patient)


def render(graph: FactGraph, *, include_patient: bool = True) -> Episode:
    instant = parse_instant(graph.episode)
    patient_ref = (_full_url("Patient", graph.patient.id) if include_patient else f"Patient/{graph.patient.id}")
    entries: list[tuple[str, JSONObject]] = []
    if include_patient:
        entries.append(("Patient", _patient_resource(graph.patient)))
    authors = {}
    for practitioner in graph.practitioners:
        authors[practitioner.role] = _full_url("Practitioner", practitioner.id)
        entries.append(("Practitioner", {
            "resourceType": "Practitioner",
            "id": practitioner.id,
            "meta": {"tag": [OVERLAY_TAG]},
            "identifier": [{"system": NPI, "value": practitioner.npi}],
            "name": [{"family": practitioner.family, "given": [practitioner.given], "prefix": ["Dr."]}],
        }))
    author = authors["rendering"]

    facts = {fact.key: fact for fact in graph.facts}
    imaging = facts["imaging_finding"]
    study_id = stable_id("mv-is", graph.seed, graph.scenario, graph.episode)
    study_url = _full_url("ImagingStudy", study_id)
    entries.append(("ImagingStudy", {
        "resourceType": "ImagingStudy",
        "id": study_id,
        "meta": {"tag": [OVERLAY_TAG]},
        "status": "available",
        "subject": {"reference": patient_ref},
        "started": f"{imaging.date}T15:30:00Z",
        "modality": [{"system": DICOM, "code": "MR"}],
        "numberOfSeries": 4,
        "description": STUDY_DESCRIPTION[graph.scenario],
    }))

    spans: dict[str, list[Span]] = {fact.id: [] for fact in graph.facts}
    documents: list[str] = []
    for name, keys in NOTES[graph.scenario].items():
        note = _compose(graph, name, keys)
        doc_id = stable_id("mv-doc", graph.seed, graph.scenario, graph.episode, name)
        reference = f"DocumentReference/{doc_id}"
        documents.append(reference)
        for fact_id, start, end in note.spans:
            spans[fact_id].append(Span(reference, start, end))
        when = imaging.date if name == "radiology" else (instant.date() - dt.timedelta(days=1)).isoformat()
        code, title = NOTE_TITLES[name]
        resource: JSONObject = {
            "resourceType": "DocumentReference",
            "id": doc_id,
            "meta": {"tag": [OVERLAY_TAG]},
            "status": "current",
            "docStatus": "final",
            "type": {"coding": [{"system": LOINC, "code": code}], "text": title},
            "category": [{"coding": [{"system": NOTE_CATEGORY, "code": "clinical-note"}]}],
            "subject": {"reference": patient_ref},
            "date": f"{when}T16:00:00Z",
            "author": [{"reference": author}],
            "content": [{"attachment": {
                "contentType": "text/plain",
                "language": "en-US",
                "title": title,
                "data": base64.b64encode(note.text.encode("ascii")).decode("ascii"),
            }}],
        }
        if name == "radiology":
            resource["context"] = {"related": [{"reference": study_url}]}
        entries.append(("DocumentReference", resource))

    for key, fact in sorted(facts.items()):
        if fact.kind == "diagnosis":
            entries.append(("Condition", {
                "resourceType": "Condition",
                "id": stable_id("mv-cond", graph.seed, graph.scenario, graph.episode, key),
                "meta": {"tag": [OVERLAY_TAG]},
                "clinicalStatus": {"coding": [{
                    "system": "http://terminology.hl7.org/CodeSystem/condition-clinical", "code": "active"}]},
                "category": [{"coding": [{"system": CONDITION_CATEGORY, "code": "encounter-diagnosis"}]}],
                "code": {"coding": [{"system": ICD10CM, "code": str(fact.value)}]},
                "subject": {"reference": patient_ref},
                "recordedDate": fact.date,
            }))
        elif fact.kind == "measurement" and fact.unit in ("{score}", "%", "kg/m2"):
            observation_code = {
                "pain_score": (LOINC, "72514-3"),
                "stale_pain_score": (LOINC, "72514-3"),
                "functional_baseline": (LOCAL_OBSERVATION, "oswestry-disability-index"),
                "body_mass_index": (LOINC, "39156-5"),
            }[key]
            entries.append(("Observation", {
                "resourceType": "Observation",
                "id": stable_id("mv-obs", graph.seed, graph.scenario, graph.episode, key),
                "meta": {"tag": [OVERLAY_TAG]},
                "status": "final",
                "category": [{"coding": [{"system": OBSERVATION_CATEGORY, "code": "survey"
                                          if fact.unit != "kg/m2" else "vital-signs"}]}],
                "code": {"coding": [{"system": observation_code[0], "code": observation_code[1]}]},
                "subject": {"reference": patient_ref},
                "effectiveDateTime": f"{fact.date}T15:00:00Z",
                "valueQuantity": {"value": fact.value, "unit": fact.unit,
                                  "system": "http://unitsofmeasure.org", "code": fact.unit},
            }))

    bundle: JSONObject = {
        "resourceType": "Bundle",
        "type": "transaction",
        "entry": [
            {"fullUrl": _full_url(kind, str(resource["id"])), "resource": resource,
             "request": {"method": "PUT", "url": f"{kind}/{resource['id']}"}}
            for kind, resource in entries
        ],
    }
    final = graph.with_provenance({k: tuple(v) for k, v in spans.items()}, tuple(documents))
    return Episode(final, bundle)


def note_text(bundle: JSONObject, reference: str) -> str:
    """The decoded text of a DocumentReference in an overlay or in a resource read back."""
    resource_type, _, identity = reference.partition("/")
    for entry in bundle.get("entry", []):
        resource = entry["resource"]
        if resource["resourceType"] == resource_type and resource["id"] == identity:
            return document_text(resource)
    raise KeyError(reference)


def document_text(resource: JSONObject) -> str:
    data = resource["content"][0]["attachment"]["data"]
    return base64.b64decode(str(data)).decode("ascii")
