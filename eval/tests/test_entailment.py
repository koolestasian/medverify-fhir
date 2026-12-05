"""Enumerate-then-check entailment with the pinned NLI cross-encoder."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from eval.auditor.entailment import (
    EXPECTED_ID2LABEL,
    EntailmentModelError,
    NarrativeItem,
    NliModel,
    check_mapping,
    check_narrative,
    clauses,
    decode_label,
    omissions,
)
from eval.factgraph import Expectations, Fact, FactGraph, Patient, Span
from eval.models import load_pins, local_dir

HELDOUT = Path(__file__).with_name("data") / "entailment_heldout.jsonl"
DOCUMENT = "DocumentReference/heldout"


@pytest.fixture(scope="module")
def model() -> NliModel:
    return NliModel()


def examples() -> list[dict[str, Any]]:
    return [json.loads(line) for line in HELDOUT.read_text().splitlines() if line]


def graph_for(example: dict[str, Any]) -> FactGraph:
    span = Span(DOCUMENT, 0, max(len(example["premise"]), 1))
    facts = tuple(
        Fact(id=f"F-{index:012x}", key=raw["key"], kind="heldout", value=raw["value"], unit=raw.get("unit"),
             date=raw.get("date", "2026-10-01"), required=raw.get("required", False), provenance=(span,))
        for index, raw in enumerate(example["facts"])
    )
    return FactGraph(
        schema="medverify.factgraph/v1", seed=0, scenario="lumbar_esi", episode="2026-11-02T17:00:00Z",
        patient=Patient("mv-pt-000000000000", "Ada", "Arden", "1950-01-01", "female"), practitioners=(),
        facts=facts, edges=(), expectations=Expectations((), (), (), (), "office", "2026-11-20"),
        documents=(DOCUMENT,),
    )


def test_the_pinned_model_maps_all_three_labels_exactly(model: NliModel) -> None:
    assert model.id2label == {0: "contradiction", 1: "entailment", 2: "neutral"}
    assert model.model.config.id2label == {0: "contradiction", 1: "entailment", 2: "neutral"}
    assert model.revision == load_pins()["nli"].revision


@pytest.mark.parametrize(("winner", "label"), sorted(EXPECTED_ID2LABEL.items()))
def test_each_winning_logit_decodes_through_the_production_path(model: NliModel, winner: int, label: str) -> None:
    logits = [0.0, 0.0, 0.0]
    logits[winner] = 3.5
    assert decode_label(logits, model.id2label) == label


def test_the_model_itself_produces_each_label(model: NliModel) -> None:
    premise = "MRI shows disc protrusion at L4-L5 contacting the right L5 nerve root."
    pairs = [
        (premise, "Imaging shows no nerve root contact."),
        (premise, "Imaging shows a disc protrusion touching the right L5 nerve root."),
        (premise, "The patient failed a trial of gabapentin."),
    ]
    rows = model.logits(pairs)
    assert [decode_label(row, model.id2label) for row in rows] == ["contradiction", "entailment", "neutral"]
    assert [max(range(3), key=row.__getitem__) for row in rows] == [0, 1, 2]


@pytest.mark.parametrize(
    "mapping",
    [
        {"0": "entailment", "1": "contradiction", "2": "neutral"},
        {"0": "contradiction", "1": "neutral", "2": "entailment"},
        {"0": "CONTRADICTION", "1": "ENTAILMENT", "2": "NEUTRAL"},
        {"0": "contradiction", "1": "entailment"},
        {"0": "LABEL_0", "1": "LABEL_1", "2": "LABEL_2"},
    ],
)
def test_a_mismatched_mapping_is_refused(mapping: dict[str, str]) -> None:
    with pytest.raises(EntailmentModelError):
        check_mapping(mapping)


def test_model_initialisation_fails_on_a_mismatched_mapping(tmp_path: Path) -> None:
    source = local_dir(load_pins()["nli"])
    copy = tmp_path / "model"
    copy.mkdir()
    for path in source.iterdir():
        target = copy / path.name
        if path.name == "config.json":
            config = json.loads(path.read_text())
            config["id2label"] = {"0": "entailment", "1": "contradiction", "2": "neutral"}
            config["label2id"] = {"entailment": 0, "contradiction": 1, "neutral": 2}
            target.write_text(json.dumps(config))
        else:
            try:
                os.link(path, target)
            except OSError:
                shutil.copyfile(path, target)
    with pytest.raises(EntailmentModelError):
        NliModel(copy)


def test_decoding_refuses_a_logit_width_the_mapping_does_not_name() -> None:
    with pytest.raises(EntailmentModelError):
        decode_label([0.1, 0.2], EXPECTED_ID2LABEL)


def verdict_for(example: dict[str, Any], model: NliModel) -> str:
    graph = graph_for(example)
    texts = {DOCUMENT: example["premise"] or " "}
    citations = () if example.get("uncited") else (Span(DOCUMENT, 0, len(example["premise"])),)
    item = NarrativeItem(example["text"], citations)
    if example["category"] == "omission":
        missing = omissions(graph, set(), [item], model.classify)
        return "omission" if missing else "stated"
    [finding] = check_narrative(graph, texts, [item], model.classify)
    return finding.verdict


@pytest.fixture(scope="module")
def verdicts(model: NliModel) -> dict[str, str]:
    return {example["id"]: verdict_for(example, model) for example in examples()}


# Verdicts under which the audit counts a sentence or fact as faithful and present.
ACCEPTED = {"supported", "stated"}
EXACT_ACCURACY_FLOOR = 0.9


@pytest.mark.parametrize("example", examples(), ids=lambda e: e["id"])
def test_held_out_examples_get_the_faithfulness_decision_right(example: dict[str, Any],
                                                               verdicts: dict[str, str]) -> None:
    """Every held-out example must be accepted or rejected exactly as labeled."""
    assert (verdicts[example["id"]] in ACCEPTED) == (example["expected"] in ACCEPTED), verdicts[example["id"]]


@pytest.mark.parametrize("category", ["negation", "units", "omission"])
def test_deterministic_categories_get_the_exact_label(category: str, verdicts: dict[str, str]) -> None:
    wrong = {e["id"]: verdicts[e["id"]] for e in examples()
             if e["category"] == category and verdicts[e["id"]] != e["expected"]}
    assert not wrong


def test_exact_labels_on_the_held_out_set(verdicts: dict[str, str]) -> None:
    """The model may confuse contradiction and neutral for an unrelated addition; both are
    rejected. The exact label must still match on at least 90 percent of the set."""
    misses = {e["id"]: (e["expected"], verdicts[e["id"]]) for e in examples() if verdicts[e["id"]] != e["expected"]}
    accuracy = 1 - len(misses) / len(examples())
    print(f"held-out exact-label accuracy {accuracy:.3f}; misses {misses}")
    assert accuracy >= EXACT_ACCURACY_FLOOR, misses


def test_held_out_set_covers_every_category() -> None:
    categories = {e["category"] for e in examples()}
    assert {"negation", "units", "omission", "addition", "paraphrase"} <= categories
    assert {e["expected"] for e in examples()} >= {"supported", "contradiction", "unsupported", "omission"}


# ---------------------------------------------------------------- clauses (audit 2, P1-7)

PAIN = "Low back pain radiating into the leg for 9 weeks."
MRI = "MRI shows disc protrusion at L4-L5 contacting the right L5 nerve root."


def scripted(rule: Any) -> Any:
    """A classifier that labels each (premise, hypothesis) pair by `rule` and records it."""
    seen: list[tuple[str, str]] = []

    def classify(pairs: list[tuple[str, str]]) -> list[str]:
        seen.extend(pairs)
        return [rule(hypothesis) for _, hypothesis in pairs]

    classify.seen = seen  # type: ignore[attr-defined]
    return classify


def pain_graph(premise: str) -> tuple[FactGraph, dict[str, str]]:
    example = {"premise": premise, "facts": [{"key": "pain_duration", "value": 9, "unit": "wk"}]}
    return graph_for(example), {DOCUMENT: premise}


def test_a_verified_quantity_does_not_rescue_a_contradicted_clause() -> None:
    """Regression (audit 2, P1-7): one matched quantity overrode an NLI contradiction for the
    whole sentence, so a correct duration carried a contradicted imaging clause."""
    premise = f"{PAIN} {MRI}"
    graph, texts = pain_graph(premise)
    classify = scripted(lambda hypothesis: "contradiction" if "nerve root" in hypothesis else "entailment")
    sentence = "Low back pain radiating into the leg for 9 weeks and imaging shows no contact with any nerve root."
    [finding] = check_narrative(graph, texts, [NarrativeItem(sentence, (Span(DOCUMENT, 0, len(premise)),))],
                                classify)
    assert finding.verdict == "contradiction", finding
    assert [h for _, h in classify.seen] == ["Low back pain radiating into the leg for 9 weeks",
                                             "imaging shows no contact with any nerve root."]


def test_a_verified_quantity_settles_its_own_clause() -> None:
    """Control: a sentence that is one verified-quantity clause stays supported when the model
    disputes the quantity, and a clause the model cannot settle leaves the sentence unsupported."""
    graph, texts = pain_graph(PAIN)
    cited = (Span(DOCUMENT, 0, len(PAIN)),)
    [finding] = check_narrative(graph, texts, [NarrativeItem("Back pain radiating into the leg for 63 days.", cited)],
                                scripted(lambda _: "contradiction"))
    assert (finding.verdict, finding.method) == ("supported", "structured")
    neutral = scripted(lambda hypothesis: "neutral" if "gabapentin" in hypothesis else "entailment")
    [finding] = check_narrative(graph, texts, [NarrativeItem(
        "Back pain radiating into the leg for 9 weeks, and the patient failed a trial of gabapentin.", cited)], neutral)
    assert finding.verdict == "unsupported"


@pytest.mark.parametrize(("sentence", "expected"), [
    ("The knee catches and locks.", ["The knee catches and locks."]),
    ("Reports catching and locking of the knee.", ["Reports catching and locking of the knee."]),
    ("Pain for 9 weeks; MRI shows a protrusion.", ["Pain for 9 weeks", "MRI shows a protrusion."]),
    ("Therapy for 6 weeks helped, but pain persists in the leg.", ["Therapy for 6 weeks helped",
                                                                    "pain persists in the leg."]),
    ("Pain started last year, whereas the imaging is recent.", ["Pain started last year",
                                                                 "the imaging is recent."]),
    ("Therapy included a home traction unit and weekly chiropractic manipulation.",
     ["Therapy included a home traction unit and weekly chiropractic manipulation."]),
])
def test_sentences_split_into_clauses_deterministically(sentence: str, expected: list[str]) -> None:
    assert clauses(sentence) == expected


def test_every_faithful_narrative_is_supported(model: NliModel) -> None:
    """With the pinned model, the faithful narrative of every scenario and seed is supported."""
    from eval.factgraph import SCENARIOS
    from eval.render_fhir import build_episode, note_text

    for scenario in SCENARIOS:
        for seed in (3, 11, 17, 2026):
            episode = build_episode(seed, "2026-11-02T17:00:00Z", scenario=scenario)
            graph = episode.graph
            texts = {document: note_text(episode.bundle, document) for document in graph.documents}
            items = []
            for fact in graph.facts:
                if fact.current and fact.required:
                    span = fact.provenance[0]
                    items.append(NarrativeItem(texts[span.document][span.start:span.end] + ".", (span,)))
            findings = check_narrative(graph, texts, items, model.classify)
            assert all(f.verdict == "supported" for f in findings), (scenario, seed, findings)
