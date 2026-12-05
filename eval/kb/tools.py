"""Serve the compiled knowledge base through the three open-book tools.

`KnowledgeBase.open` checks every file of the index against index.json and the kb_id before
answering anything, so all open-book arms read byte-identical material. `call` validates tool
arguments against the published schema and returns JSON-ready results with citations (clause,
source, section, URL) and effective dates.

`search_policy` fuses BM25 over passages with dense cosine similarity by reciprocal rank;
ties break on clause ID, and dense scores are compared after rounding, so the ranking does not
depend on floating-point noise. `lookup_icd10` and `lookup_edit_table` are exact,
version-aware lookups: they answer only from the release or quarter in force on the date of
service and never guess a near match.
"""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import json
import math
import re
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from eval.kb.build import (
    DEFAULT_INDEX,
    INDEX_SCHEMA,
    KnowledgeBaseError,
    canonical,
    sha256_file,
)

RRF_K = 60
BM25_K1 = 1.2
BM25_B = 0.75
DENSE_DECIMALS = 5
TOKEN = re.compile(r"[a-z0-9]+(?:\.[a-z0-9]+)*")
STOPWORDS = frozenset(
    ["a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "has", "have", "in", "is", "it", "its", "may", "must", "no", "not", "of", "on", "or", "that", "the", "their", "this", "to", "with", "within"]
)
ICD10_RELEASES = (("FY2027", dt.date(2026, 10, 1), dt.date(2027, 10, 1), "cdc-icd-10-cm-fy2027"),)
QUARTER_SPANS = (("2026q3", dt.date(2026, 7, 1), dt.date(2026, 10, 1)), ("2026q4", dt.date(2026, 10, 1), dt.date(2027, 1, 1)))
CODE_SHAPE = re.compile(r"[A-Z][0-9][0-9A-Z](?:\.?[0-9A-Z]{1,4})?")
LOOSE_SHAPE = re.compile(r"[A-Za-z][0-9A-Za-z.]{2,7}")


class ToolError(ValueError):
    """Arguments a tool refuses; the message is safe to return to an agent."""


def tokens(text: str) -> list[str]:
    return [token for token in TOKEN.findall(text.lower()) if token not in STOPWORDS]


def _date(value: Any, name: str) -> dt.date:
    if not isinstance(value, str):
        raise ToolError(f"{name} must be a date string")
    try:
        return dt.date.fromisoformat(value)
    except ValueError as error:
        raise ToolError(f"{name} must be YYYY-MM-DD") from error


@dataclass(frozen=True)
class _Clause:
    id: str
    title: str
    source: str
    section: str
    effective: str
    expires: str | None

    def in_force(self, day: dt.date) -> bool:
        return dt.date.fromisoformat(self.effective) <= day and (
            self.expires is None or day < dt.date.fromisoformat(self.expires)
        )


class KnowledgeBase:
    def __init__(self, directory: Path, listing: dict[str, Any], embed: Callable[[list[str]], Any] | None) -> None:
        import numpy as np

        self.directory = directory
        self.kb_id: str = listing["kb_id"]
        self.embedding_model: str = listing["embedding_model"]
        self.schema: dict[str, Any] = json.loads((directory / "tool_schema.json").read_text(encoding="utf-8"))
        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        self.sources: dict[str, dict[str, Any]] = manifest["sources"]
        self.clauses: dict[str, _Clause] = {}
        for line in (directory / "clauses.jsonl").read_text(encoding="utf-8").splitlines():
            raw = json.loads(line)
            self.clauses[raw["id"]] = _Clause(raw["id"], raw["title"], raw["source"], raw["section"],
                                              raw["effective"], raw["expires"])
        self.chunks = [json.loads(line) for line in (directory / "chunks.jsonl").read_text(encoding="utf-8").splitlines()]
        with (directory / "embeddings.npy").open("rb") as stream:
            self.vectors = np.load(stream, allow_pickle=False)
        if self.vectors.shape[0] != len(self.chunks):
            raise KnowledgeBaseError("embeddings and passages disagree")
        self._embed = embed
        self._bm25_setup()
        self._icd10 = self._load_icd10()
        self._edits = {quarter: self._load_edits(quarter) for quarter, _, _ in QUARTER_SPANS}

    # ------------------------------------------------------------ opening

    @classmethod
    def open(cls, directory: Path = DEFAULT_INDEX, *, embed: Callable[[list[str]], Any] | None = None) -> KnowledgeBase:
        listing_path = directory / "index.json"
        if not listing_path.is_file():
            raise KnowledgeBaseError(f"{directory} holds no compiled knowledge base; "
                                     "run python scripts/prepare_eval.py auditor")
        listing = json.loads(listing_path.read_text(encoding="utf-8"))
        if listing.get("schema") != INDEX_SCHEMA:
            raise KnowledgeBaseError("unsupported knowledge base index")
        body = {key: value for key, value in listing.items() if key != "kb_id"}
        if hashlib.sha256(canonical(body)).hexdigest() != listing.get("kb_id"):
            raise KnowledgeBaseError("index.json does not match its kb_id")
        present = {
            path.relative_to(directory).as_posix()
            for path in directory.rglob("*")
            if path.is_file() and path.name != "index.json"
        }
        if present != set(listing["files"]):
            raise KnowledgeBaseError("the index directory holds files other than those it lists")
        for name, digest in listing["files"].items():
            path = directory / name
            if path.is_symlink() or sha256_file(path) != digest:
                raise KnowledgeBaseError(f"index file {name} differs from index.json")
        return cls(directory, listing, embed)

    def identity(self) -> dict[str, str]:
        return {
            "kb_id": self.kb_id,
            "tool_schema_sha256": sha256_file(self.directory / "tool_schema.json"),
            "manifest_sha256": sha256_file(self.directory / "manifest.json"),
        }

    # ------------------------------------------------------------ search

    def _bm25_setup(self) -> None:
        self._doc_tokens = [Counter(tokens(chunk["text"] + " " + self.clauses[chunk["clause"]].title))
                            for chunk in self.chunks]
        self._doc_len = [sum(counter.values()) for counter in self._doc_tokens]
        self._avg_len = sum(self._doc_len) / max(len(self._doc_len), 1)
        df: Counter[str] = Counter()
        for counter in self._doc_tokens:
            df.update(counter.keys())
        n = len(self._doc_tokens)
        self._idf = {term: math.log(1 + (n - count + 0.5) / (count + 0.5)) for term, count in df.items()}

    def _bm25(self, query: str) -> list[float]:
        terms = tokens(query)
        scores = []
        for counter, length in zip(self._doc_tokens, self._doc_len):
            score = 0.0
            for term in terms:
                tf = counter.get(term, 0)
                if tf:
                    idf = self._idf[term]
                    score += idf * tf * (BM25_K1 + 1) / (tf + BM25_K1 * (1 - BM25_B + BM25_B * length / self._avg_len))
            scores.append(round(score, 9))
        return scores

    def _dense(self, query: str) -> list[float]:
        if self._embed is None:
            from eval.kb.embed import Embedder

            embedder = Embedder()
            if embedder.revision != self.embedding_model:
                raise KnowledgeBaseError("the query encoder differs from the index encoder")
            self._embed = embedder.encode
        vector = self._embed([query])[0]
        return [round(float(value), DENSE_DECIMALS) for value in self.vectors @ vector]

    def search_policy(self, query: str, k: int = 5, as_of: str | None = None) -> dict[str, Any]:
        day = _date(as_of, "as_of") if as_of is not None else None
        eligible = [i for i, chunk in enumerate(self.chunks)
                    if day is None or self.clauses[chunk["clause"]].in_force(day)]
        lexical = self._bm25(query)
        dense = self._dense(query)
        fused: dict[int, float] = {}
        for scores in (lexical, dense):
            ranked = sorted(eligible, key=lambda i: (-scores[i], self.chunks[i]["chunk"]))
            for rank, index in enumerate(ranked, start=1):
                fused[index] = fused.get(index, 0.0) + 1.0 / (RRF_K + rank)
        best: dict[str, tuple[float, int]] = {}
        for index, score in fused.items():
            clause = self.chunks[index]["clause"]
            if clause not in best or (score, -index) > (best[clause][0], -best[clause][1]):
                best[clause] = (score, index)
        ordered = sorted(best.items(), key=lambda item: (-round(item[1][0], 12), item[0]))[:k]
        return {"results": [self._cite(clause, self.chunks[index]["text"], rank)
                            for rank, (clause, (_, index)) in enumerate(ordered, start=1)]}

    def _cite(self, clause_id: str, passage: str, rank: int) -> dict[str, Any]:
        clause = self.clauses[clause_id]
        source = self.sources[clause.source]
        return {
            "rank": rank,
            "clause": clause.id,
            "title": clause.title,
            "passage": passage,
            "citation": self.citation(clause_id),
            "effective": clause.effective,
            "expires": clause.expires,
            "source_revision": source["revision"],
        }

    def citation(self, clause_id: str) -> dict[str, Any]:
        clause = self.clauses[clause_id]
        source = self.sources[clause.source]
        return {"clause": clause.id, "source": source["title"], "section": clause.section, "url": source.get("url")}

    # ------------------------------------------------------------ ICD-10-CM

    def _load_icd10(self) -> dict[str, str]:
        table = {}
        for line in (self.directory / "icd10cm-FY2027.txt").read_text(encoding="ascii").splitlines():
            code, _, description = line.partition(" ")
            table[code] = description.strip()
        return table

    def lookup_icd10(self, code: str, date_of_service: str) -> dict[str, Any]:
        day = _date(date_of_service, "date_of_service")
        release = next((r for r in ICD10_RELEASES if r[1] <= day < r[2]), None)
        if release is None:
            raise ToolError(f"no ICD-10-CM release in the knowledge base covers {day.isoformat()}")
        name, start, end, clause = release
        result: dict[str, Any] = {
            "code": code,
            "release": name,
            "effective": start.isoformat(),
            "expires": end.isoformat(),
            "citation": self.citation(clause),
        }
        if not LOOSE_SHAPE.fullmatch(code):
            return {**result, "valid": False, "reason": "not an ICD-10-CM code"}
        if code != code.upper():
            return {**result, "valid": False, "reason": "codes are upper case"}
        if "." in code and (code.count(".") > 1 or code.index(".") != 3):
            return {**result, "valid": False, "reason": "the dot belongs after the third character"}
        if not CODE_SHAPE.fullmatch(code):
            return {**result, "valid": False, "reason": "not an ICD-10-CM code"}
        compact = code.replace(".", "")
        if compact in self._icd10:
            return {**result, "valid": True, "description": self._icd10[compact]}
        if any(known.startswith(compact) for known in self._icd10):
            return {**result, "valid": False, "reason": "a category header, not a complete code"}
        return {**result, "valid": False, "reason": f"not in the {name} release"}

    # ------------------------------------------------------------ edit tables

    def _load_edits(self, quarter: str) -> dict[str, list[dict[str, str]]]:
        tables = {}
        for kind in ("ptp", "mue"):
            with (self.directory / "edits" / quarter / f"ncci_{kind}_synthetic.csv").open(newline="", encoding="utf-8") as f:
                tables[kind] = list(csv.DictReader(f))
        return tables

    @staticmethod
    def _active(row: Mapping[str, str], day: dt.date) -> bool:
        start = dt.date.fromisoformat(row["effective"])
        end = row["end_exclusive"]
        return start <= day and (not end or day < dt.date.fromisoformat(end))

    def lookup_edit_table(self, code: str, date_of_service: str, setting: str,
                          other_code: str | None = None) -> dict[str, Any]:
        day = _date(date_of_service, "date_of_service")
        quarter = next((q for q, start, end in QUARTER_SPANS if start <= day < end), None)
        if quarter is None:
            raise ToolError(f"no synthetic edit quarter in the knowledge base covers {day.isoformat()}")
        tables = self._edits[quarter]
        codes = [code] + ([other_code] if other_code else [])
        mue = []
        for row in tables["mue"]:
            if row["code"] in codes and row["setting"] == setting and self._active(row, day):
                mue.append({"code": row["code"], "max_units": int(row["max_units"]), "mai": int(row["mai"]),
                            "effective": row["effective"], "end_exclusive": row["end_exclusive"] or None,
                            "citation": self.citation(f"mue-mai-{row['mai']}")})
        ptp = []
        if other_code:
            pairs = {(code, other_code), (other_code, code)}
            ptp_setting = "hospital" if setting == "hospital" else "practitioner"
            for row in tables["ptp"]:
                if (row["col1"], row["col2"]) in pairs and row["setting"] == ptp_setting and self._active(row, day):
                    ptp.append({"column_one": row["col1"], "column_two": row["col2"],
                                "modifier_indicator": int(row["ccmi"]), "effective": row["effective"],
                                "end_exclusive": row["end_exclusive"] or None, "before_1996": row["prior_1996"] == "1",
                                "citation": self.citation("ncci-modifier-indicators")})
        return {
            "quarter": quarter,
            "date_of_service": day.isoformat(),
            "setting": setting,
            "mue": sorted(mue, key=lambda r: r["code"]),
            "ptp": sorted(ptp, key=lambda r: (r["column_one"], r["column_two"])),
            "citation": self.citation(f"medverify-synthetic-ncci-{quarter}"),
        }

    # ------------------------------------------------------------ dispatch

    def call(self, name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        tool = next((t for t in self.schema["tools"] if t["name"] == name), None)
        if tool is None:
            raise ToolError(f"unknown tool {name!r}")
        schema = tool["input_schema"]
        unknown = set(arguments) - set(schema["properties"])
        missing = set(schema["required"]) - set(arguments)
        if unknown or missing:
            raise ToolError(f"{name}: unknown arguments {sorted(unknown)}, missing {sorted(missing)}")
        for key, value in arguments.items():
            spec = schema["properties"][key]
            if spec["type"] == "string":
                if not isinstance(value, str) or not value:
                    raise ToolError(f"{name}: {key} must be a non-empty string")
                if len(value) > spec.get("maxLength", 10_000):
                    raise ToolError(f"{name}: {key} is too long")
                if "pattern" in spec and not re.fullmatch(spec["pattern"], value):
                    raise ToolError(f"{name}: {key} has the wrong form")
                if "enum" in spec and value not in spec["enum"]:
                    raise ToolError(f"{name}: {key} must be one of {spec['enum']}")
            elif spec["type"] == "integer" and (
                isinstance(value, bool) or not isinstance(value, int) or not spec["minimum"] <= value <= spec["maximum"]
            ):
                raise ToolError(f"{name}: {key} must be an integer from {spec['minimum']} to {spec['maximum']}")
        if name == "search_policy":
            return self.search_policy(arguments["query"], arguments.get("k", 5), arguments.get("as_of"))
        if name == "lookup_icd10":
            return self.lookup_icd10(arguments["code"], arguments["date_of_service"])
        return self.lookup_edit_table(arguments["code"], arguments["date_of_service"], arguments["setting"],
                                      arguments.get("other_code"))


def open_for_arm(arm: str, arms_file: Path | None = None) -> KnowledgeBase | None:
    """The knowledge base an arm receives: the single shared index, or None for closed-book arms."""
    from eval.kb.build import ROOT

    config = json.loads((arms_file or ROOT / "eval" / "kb" / "arms.json").read_text(encoding="utf-8"))
    if arm not in config["arms"]:
        raise KeyError(arm)
    if not config["arms"][arm]["open_book"]:
        return None
    return KnowledgeBase.open(ROOT / config["knowledge_base"]["index"])
