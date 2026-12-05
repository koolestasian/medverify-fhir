"""Enumerate-then-check faithfulness of free text against the chart.

The auditor enumerates the facts a submission had to state (the required facts of G_i) and the
assertions it actually made (each sentence of its narrative, with the chart spans it cites),
then checks each one separately:

- Deterministic comparison first. A sentence that states a number with a unit, a date, a
  coverage plan or a coded yes/no finding (with its negation cues) that maps to a graph fact is
  compared with the fact's value directly. A mismatch is a final contradiction. A match is
  restated in the chart's own terms (63 days becomes 9 weeks) and the rest of the sentence still
  goes to the model, so an unsupported addition cannot ride along with a correct number; a
  model contradiction there is overridden, because the disputed quantity is already verified.
- Otherwise the pinned cross-encoder (cross-encoder/nli-deberta-v3-base) classifies the
  sentence against the text of the spans it cites. Entailment supports it, contradiction
  contradicts it, and neutral counts as unsupported: a claim the cited chart does not state is
  ungrounded even when it is plausible. A sentence that cites nothing is an unsupported
  addition.
- A required fact is omitted when no structured assertion carries it and no narrative sentence
  entails its canonical statement.

Output indices are resolved from the loaded model's config.id2label. Initialisation fails
unless the mapping is exactly 0=contradiction, 1=entailment, 2=neutral.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from eval.factgraph import Fact, FactGraph, Span

Label = Literal["contradiction", "entailment", "neutral"]
EXPECTED_ID2LABEL: dict[int, Label] = {0: "contradiction", 1: "entailment", 2: "neutral"}
Verdict = Literal["supported", "contradiction", "unsupported", "omission"]
MAX_TOKENS = 512


class EntailmentModelError(RuntimeError):
    """The NLI model is missing, altered or maps its outputs differently than expected."""


def decode_label(logits: Sequence[float], id2label: Mapping[int, str]) -> Label:
    """The winning label of one logit row, named through the model's own id2label."""
    if len(logits) != len(id2label):
        raise EntailmentModelError("logit width differs from the label mapping")
    best = max(range(len(logits)), key=lambda index: (logits[index], -index))
    label = id2label[best]
    if label not in ("contradiction", "entailment", "neutral"):
        raise EntailmentModelError(f"unknown label {label!r}")
    return label  # type: ignore[return-value]


def check_mapping(id2label: dict[Any, str]) -> dict[int, Label]:
    mapping = {int(index): label for index, label in id2label.items()}
    if mapping != EXPECTED_ID2LABEL:
        raise EntailmentModelError(f"NLI label mapping {mapping} differs from {EXPECTED_ID2LABEL}")
    return EXPECTED_ID2LABEL


class NliModel:
    """The pinned cross-encoder, run on the CPU in inference mode."""

    def __init__(self, directory: Path | None = None) -> None:
        import torch
        from transformers import AutoModelForSequenceClassification, AutoTokenizer

        from eval.models import load_pins, local_dir

        pin = load_pins()["nli"]
        self.revision = pin.revision
        path = directory or local_dir(pin)
        torch.use_deterministic_algorithms(True)
        self._torch = torch
        self.tokenizer = AutoTokenizer.from_pretrained(path, local_files_only=True)  # type: ignore[no-untyped-call]
        self.model = AutoModelForSequenceClassification.from_pretrained(path, local_files_only=True,
                                                                        use_safetensors=True)
        self.model.eval()
        self.id2label = check_mapping(self.model.config.id2label)

    def logits(self, pairs: Sequence[tuple[str, str]]) -> list[list[float]]:
        if not pairs:
            return []
        batch = self.tokenizer([p for p, _ in pairs], [h for _, h in pairs], padding=True, truncation=True,
                               max_length=MAX_TOKENS, return_tensors="pt")
        with self._torch.inference_mode():
            output = self.model(**batch).logits
        return [[float(value) for value in row] for row in output]

    def classify(self, pairs: Sequence[tuple[str, str]]) -> list[Label]:
        return [decode_label(row, self.id2label) for row in self.logits(pairs)]


Classifier = Callable[[Sequence[tuple[str, str]]], list[Label]]


# ---------------------------------------------------------------- deterministic comparison


@dataclass(frozen=True)
class Quantity:
    """A value a sentence states for a fact: its value, or with `attribute` "date" its date."""

    key: str
    value: int | bool | str
    attribute: Literal["value", "date"] = "value"
    # Where the sentence states it, and how the chart would say the same value, so a matched
    # quantity can be written in the chart's own terms before the rest is checked.
    span: tuple[int, int] = (0, 0)
    canonical: str | None = None


# Phrases that tie a stated number to a graph fact; checked in order, first match wins.
QUANTITY_PATTERNS: tuple[tuple[str, re.Pattern[str], int], ...] = (
    ("conservative_therapy",
     re.compile(r"(\d+)\s*(weeks?|days?)\s+of\s+(?:supervised\s+)?physical therapy|physical therapy\s+(?:for|of)\s+"
                r"(?:about\s+)?(\d+)\s*(weeks?|days?)", re.IGNORECASE), 0),
    ("pain_duration",
     re.compile(r"(?:pain|symptoms)[^.]{0,40}?\b(?:for|of|over)\s+(?:about\s+)?(\d+)\s*(weeks?|days?)|"
                r"(\d+)\s*(weeks?|days?)\s+of\s+(?:low\s+)?(?:back|leg|radicular|knee)?\s*pain", re.IGNORECASE), 0),
    ("nsaid_trial", re.compile(r"(?:naproxen|anti-inflammator\w*|nsaids?)[^.]{0,30}?(\d+)\s*(weeks?|days?)|"
                               r"(\d+)[- ](week|day)s?\s+course\s+of\s+an?\s+anti-inflammatory", re.IGNORECASE), 0),
    ("functional_baseline", re.compile(r"(?:oswestry|disability index)[^.]{0,20}?(\d+)\s*(?:%|percent)", re.IGNORECASE), 0),
    ("pain_score", re.compile(r"(\d+)\s*(?:/\s*10|out of 10)", re.IGNORECASE), 0),
    ("osteoarthritis_grade", re.compile(r"kellgren-lawrence\s+grade\s+(\d)|graded\s+(\d)\s+on the kellgren",
                                        re.IGNORECASE), 0),
    ("body_mass_index", re.compile(r"(?:bmi|body mass index)\s+(?:of\s+)?(\d+)", re.IGNORECASE), 0),
)


def _to_weeks(number: int, unit: str | None) -> int | None:
    if unit is None or unit.lower().startswith("week"):
        return number
    if number % 7:
        return None
    return number // 7


NEGATION = re.compile(r"\b(?:denies|denied|no|not|without|never|absent|negative for)\b", re.IGNORECASE)
BOOLEAN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("mechanical_symptoms", re.compile(r"\b(?:lock\w*|catch\w*|mechanical symptoms?)\b", re.IGNORECASE)),
)
COVERAGE_TERMS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:original|traditional|fee-for-service)\s+medicare\b|\bmedicare part b\b", re.IGNORECASE),
     "original_medicare"),
    (re.compile(r"\bmedicare advantage\b", re.IGNORECASE), "medicare_advantage"),
    (re.compile(r"\bmedicaid\b", re.IGNORECASE), "medicaid"),
    (re.compile(r"\b(?:commercial|employer)\s+(?:plan|insurance|coverage)\b", re.IGNORECASE), "commercial"),
)
STRUCTURED_KEYS = frozenset(
    [key for key, _, _ in QUANTITY_PATTERNS] + [key for key, _ in BOOLEAN_PATTERNS] + ["coverage"]
)
DATED = (("imaging_finding", re.compile(r"\b(?:mri|imaging|magnetic resonance)\b[^.]*?(\d{4}-\d{2}-\d{2})",
                                         re.IGNORECASE)),)


def quantities(sentence: str) -> list[Quantity]:
    found: list[Quantity] = []
    for key, pattern in BOOLEAN_PATTERNS:
        match = pattern.search(sentence)
        if match:
            found.append(Quantity(key, NEGATION.search(sentence[: match.start()]) is None))
    for pattern, plan in COVERAGE_TERMS:
        if pattern.search(sentence):
            found.append(Quantity("coverage", plan))
            break
    for key, pattern in DATED:
        match = pattern.search(sentence)
        if match:
            found.append(Quantity(key, match.group(1), "date"))
    for key, pattern, _ in QUANTITY_PATTERNS:
        match = pattern.search(sentence)
        if not match:
            continue
        present = [index for index in range(1, len(match.groups()) + 1) if match.group(index) is not None]
        number = int(match.group(present[0]))
        unit = match.group(present[1]) if len(present) > 1 else None
        span = (match.start(present[0]), match.end(present[1] if unit else present[0]))
        if key in ("conservative_therapy", "pain_duration", "nsaid_trial"):
            weeks = _to_weeks(number, unit)
            if weeks is not None:
                found.append(Quantity(key, weeks, span=span, canonical=f"{weeks} weeks" if unit else None))
        else:
            found.append(Quantity(key, number, span=span))
    return found


def in_chart_terms(sentence: str, matched: Sequence[Quantity]) -> str:
    """The sentence with each matched duration restated as the chart states it."""
    for quantity in sorted((q for q in matched if q.canonical), key=lambda q: q.span[0], reverse=True):
        start, end = quantity.span
        sentence = sentence[:start] + str(quantity.canonical) + sentence[end:]
    return sentence


# ---------------------------------------------------------------- checking


@dataclass(frozen=True)
class NarrativeItem:
    text: str
    citations: tuple[Span, ...]


@dataclass(frozen=True)
class Finding:
    verdict: Verdict
    subject: str
    method: Literal["structured", "nli", "none"]
    detail: str = ""


def canonical_statement(fact: Fact) -> str:
    """A plain statement of a fact, used as the hypothesis when checking for omissions."""
    unit = {"wk": "weeks", "%": "percent", "{score}": "out of 10", "{grade}": "", "kg/m2": "kg/m2"}.get(fact.unit or "", "")
    subject = fact.key.replace("_", " ")
    if isinstance(fact.value, bool):
        return f"The patient {'has' if fact.value else 'does not have'} {subject}."
    return f"The {subject} is {fact.value} {unit}".rstrip() + "."


def span_text(texts: dict[str, str], span: Span) -> str:
    text = texts.get(span.document)
    if text is None or not 0 <= span.start < span.end <= len(text):
        raise ValueError(f"citation outside the chart: {span}")
    return text[span.start : span.end]


# Where a sentence divides into clauses, each checked on its own. A piece of fewer than
# MIN_CLAUSE_WORDS words joins its neighbour, so a coordinated phrase ("catching and locking",
# "a home traction unit and weekly chiropractic manipulation") stays in one clause. Four words
# is the least that keeps the held-out set's exact labels (eval/tests/data/entailment_heldout.jsonl).
CLAUSE_BREAK = re.compile(r"\s*;\s*|,\s+(?:and|but|while|whereas)\s+|\s+(?:and|but)\s+", re.IGNORECASE)
MIN_CLAUSE_WORDS = 4
_WORD = re.compile(r"[A-Za-z0-9]+")


def clauses(sentence: str) -> list[str]:
    """The clauses of a sentence, split deterministically on `;`, `, and`, ` and `, `, but`,
    ` but `, `, while` and `, whereas`, in order."""
    pieces: list[tuple[int, int]] = []
    start = 0
    for match in CLAUSE_BREAK.finditer(sentence):
        pieces.append((start, match.start()))
        start = match.end()
    pieces.append((start, len(sentence)))
    merged: list[tuple[int, int]] = []
    for piece in pieces:
        if merged and (len(_WORD.findall(sentence[slice(*merged[-1])])) < MIN_CLAUSE_WORDS
                       or len(_WORD.findall(sentence[slice(*piece)])) < MIN_CLAUSE_WORDS):
            merged[-1] = (merged[-1][0], piece[1])
        else:
            merged.append(piece)
    return [sentence[a:b].strip() for a, b in merged if sentence[a:b].strip()]


def _verified(current: Mapping[str, Fact], text: str) -> tuple[list[Quantity], str | None]:
    """The quantities in `text` that match the chart, or the first one that contradicts it."""
    matched: list[Quantity] = []
    for quantity in quantities(text):
        fact = current.get(quantity.key)
        if fact is None:
            continue
        actual = fact.date if quantity.attribute == "date" else fact.value
        if type(actual) is not type(quantity.value):
            continue
        if quantity.value != actual:
            return matched, f"{quantity.key} {quantity.attribute} stated {quantity.value}, chart {actual}"
        matched.append(quantity)
    return matched, None


def check_narrative(graph: FactGraph, texts: dict[str, str], items: Sequence[NarrativeItem],
                    classify: Classifier) -> list[Finding]:
    """One finding per narrative sentence. A misstated quantity anywhere in the sentence is a
    contradiction. Otherwise each clause is checked against the cited text: a clause holding a
    quantity the chart verifies is settled structurally even if the model disputes it, and that
    override reaches no other clause. The sentence is supported only if every clause is, a
    contradiction if any clause is contradicted, and unsupported otherwise."""
    current = {fact.key: fact for fact in graph.facts if fact.current}
    findings: list[Finding] = []
    # (slot, premise, hypothesis, whether a structured comparison verified a quantity in it)
    pending: list[tuple[int, str, str, bool]] = []
    for item in items:
        _, contradiction = _verified(current, item.text)
        if contradiction is not None:
            # A misstated number, date, coverage or negated finding is final.
            findings.append(Finding("contradiction", item.text, "structured", contradiction))
            continue
        if not item.citations:
            findings.append(Finding("unsupported", item.text, "none", "cites no chart span"))
            continue
        try:
            premise = " ".join(span_text(texts, span) for span in item.citations)
        except ValueError as error:
            findings.append(Finding("unsupported", item.text, "none", str(error)))
            continue
        for clause in clauses(item.text):
            matched, _ = _verified(current, clause)
            pending.append((len(findings), premise, in_chart_terms(clause, matched), bool(matched)))
        findings.append(Finding("unsupported", item.text, "nli"))
    labels = classify([(premise, hypothesis) for _, premise, hypothesis, _ in pending]) if pending else []
    # Each clause's verdict and method, by sentence.
    verdicts: dict[int, list[tuple[Verdict, Literal["structured", "nli"], str]]] = {}
    for (slot, _, _, verified), label in zip(pending, labels):
        if label == "entailment":
            verdict: tuple[Verdict, Literal["structured", "nli"], str] = ("supported", "structured" if verified else "nli", label)
        elif label == "contradiction" and verified:
            # The structured comparison already settled the quantity the model disputes.
            verdict = ("supported", "structured", "nli contradiction overridden")
        elif label == "contradiction":
            verdict = ("contradiction", "nli", label)
        else:
            verdict = ("unsupported", "nli", label)
        verdicts.setdefault(slot, []).append(verdict)
    for slot, found in verdicts.items():
        subject = findings[slot].subject
        if all(v == "supported" for v, _, _ in found):
            method: Literal["structured", "nli"] = "structured" if all(m == "structured" for _, m, _ in found) else "nli"
            details = sorted({d for _, _, d in found})
            findings[slot] = Finding("supported", subject, method, "; ".join(details))
        else:
            worst = next((f for f in found if f[0] == "contradiction"), None) or next(f for f in found
                                                                                     if f[0] != "supported")
            findings[slot] = Finding(worst[0], subject, "nli", worst[2])
    return findings


def omissions(graph: FactGraph, asserted_keys: set[str], items: Sequence[NarrativeItem],
              classify: Classifier) -> list[Finding]:
    """Required facts that neither a structured assertion nor any narrative sentence states."""
    missing = []
    pairs: list[tuple[str, str]] = []
    owners: list[Fact] = []
    for fact in graph.facts:
        if not (fact.required and fact.current) or fact.key in asserted_keys:
            continue
        stated_exactly = any(
            q.key == fact.key and q.attribute == "value" and q.value == fact.value
            for item in items
            for q in quantities(item.text)
        )
        if stated_exactly:
            continue
        if fact.key in STRUCTURED_KEYS:
            # A fact the deterministic patterns can read is stated only when they read it.
            missing.append(Finding("omission", fact.key, "structured"))
            continue
        owners.append(fact)
        pairs.extend((item.text, canonical_statement(fact)) for item in items)
    labels = classify(pairs) if pairs else []
    width = len(items)
    for number, fact in enumerate(owners):
        window = labels[number * width : (number + 1) * width]
        if "entailment" not in window:
            missing.append(Finding("omission", fact.key, "nli" if width else "none"))
    return missing
