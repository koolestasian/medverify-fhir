"""Pin and compile the shared open-book knowledge base.

    python -m eval.kb.build manifest [--check]   write or confirm eval/kb/manifest.json
    python -m eval.kb.build index [--out DIR]    compile the immutable index (default .cache/eval/kb/index)

The manifest pins every source (revision, effective dates, URL and the digests of the local
inputs that stand for it) and every clause file by SHA-256. The index holds the clause text in
passages, their dense embeddings, the CDC FY2027 ICD-10-CM table, both synthetic edit quarters
and the tool schema, each listed with its digest in index.json; `kb_id` is the digest of that
listing. Every open-book arm opens the same index and checks it file by file.

Only the corpus directory, the CDC list, the synthetic catalogs and the tool schema are read.
Clause files may not carry task identifiers, fact IDs, chart resource IDs, retrieval
judgments or oracle material, and the corpus may hold nothing but flat clause files.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
KB = Path(__file__).resolve().parent
CORPUS = KB / "corpus"
MANIFEST = KB / "manifest.json"
TOOL_SCHEMA = KB / "tool_schema.json"
DEFAULT_INDEX = ROOT / ".cache" / "eval" / "kb" / "index"
CDC_CODES = ROOT / ".cache" / "data" / "icd10" / "icd10cm-codes-FY2027.txt"
CATALOG = ROOT / "data" / "eval"
QUARTERS = ("2026q3", "2026q4")
SCHEMA = "medverify.kb/v1"
INDEX_SCHEMA = "medverify.kb.index/v1"
HEADER_KEYS = ("id", "title", "source", "section", "effective")
OPTIONAL_KEYS = ("expires",)

# Material that must never reach the knowledge base: hidden facts and chart identities from the
# fact graph, task and run identities, retrieval judgments and oracle output.
FORBIDDEN = (
    (re.compile(r"\bF-[0-9a-f]{12}\b"), "fact identifier"),
    (re.compile(r"\bmv-(?:pt|pr|doc|is|obs|cond)-[0-9a-f]{12}\b"), "chart resource identifier"),
    (re.compile(r"medverify\.factgraph|medverify\.judgments|medverify\.task", re.IGNORECASE), "private schema"),
    (re.compile(r"\b(?:task|trial|run)[_ -]?id\b", re.IGNORECASE), "task or run identity"),
    (re.compile(r"\b(?:qrels?|relevance judgments?|retrieval judgments?)\b", re.IGNORECASE), "retrieval judgment"),
    (re.compile(r"\b(?:gold (?:answer|label|standard)|oracle|expected (?:outcome|answer|output))\b", re.IGNORECASE),
     "oracle material"),
    (re.compile(r"[^\x09\x0a\x20-\x7e]"), "non-ASCII character"),
)


class KnowledgeBaseError(RuntimeError):
    """The corpus, its manifest or the compiled index is invalid."""


@dataclass(frozen=True)
class Clause:
    id: str
    title: str
    source: str
    section: str
    effective: str
    expires: str | None
    text: str


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _date(text: str, where: str) -> str:
    try:
        return dt.date.fromisoformat(text).isoformat()
    except ValueError as error:
        raise KnowledgeBaseError(f"{where}: {text!r} is not a date") from error


def parse_clause(path: Path) -> Clause:
    raw = path.read_bytes()
    text = raw.decode("ascii", errors="strict") if raw.isascii() else ""
    if not text:
        raise KnowledgeBaseError(f"{path.name}: empty or not ASCII")
    if "\r" in text:
        raise KnowledgeBaseError(f"{path.name}: line endings must be LF")
    lines = text.split("\n")
    if lines[0] != "---" or "---" not in lines[1:]:
        raise KnowledgeBaseError(f"{path.name}: missing header block")
    end = lines.index("---", 1)
    header: dict[str, str] = {}
    for line in lines[1:end]:
        key, sep, value = line.partition(": ")
        if not sep or key in header or key not in HEADER_KEYS + OPTIONAL_KEYS or not value.strip():
            raise KnowledgeBaseError(f"{path.name}: bad header line {line!r}")
        header[key] = value.strip()
    missing = [key for key in HEADER_KEYS if key not in header]
    if missing:
        raise KnowledgeBaseError(f"{path.name}: header lacks {missing}")
    if header["id"] != path.stem:
        raise KnowledgeBaseError(f"{path.name}: id {header['id']!r} differs from the file name")
    body = "\n".join(lines[end + 1 :]).strip()
    if not body:
        raise KnowledgeBaseError(f"{path.name}: no clause text")
    effective = _date(header["effective"], path.name)
    expires = _date(header["expires"], path.name) if "expires" in header else None
    if expires is not None and expires <= effective:
        raise KnowledgeBaseError(f"{path.name}: expires before it takes effect")
    for pattern, rule in FORBIDDEN:
        if pattern.search(text):
            raise KnowledgeBaseError(f"{path.name}: {rule}")
    return Clause(header["id"], header["title"], header["source"], header["section"], effective, expires, body)


def load_corpus(corpus: Path = CORPUS) -> list[Clause]:
    clauses = []
    for entry in sorted(corpus.iterdir(), key=lambda p: p.name):
        if entry.is_symlink() or not entry.is_file() or entry.suffix != ".md":
            raise KnowledgeBaseError(f"corpus entry {entry.name} is not a flat clause file")
        clauses.append(parse_clause(entry))
    if not clauses:
        raise KnowledgeBaseError("the corpus is empty")
    return clauses


def _ingest_constants() -> dict[str, Any]:
    # Loaded by path: building the knowledge base must not need the compiled extension.
    spec = importlib.util.spec_from_file_location("medverify_ingest", ROOT / "python" / "medverify" / "ingest.py")
    if spec is None or spec.loader is None:
        raise KnowledgeBaseError("cannot load python/medverify/ingest.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return {
        "url": f"https://{module.HOST}{module.ARCHIVE_PATH}",
        "archive_sha256": module.SHA256,
        "codes_sha256": module.CODES_SHA256,
        "codes": module.CODE_COUNT,
    }


def sources() -> dict[str, dict[str, Any]]:
    cdc = _ingest_constants()
    catalog = json.loads((CATALOG / "manifest.json").read_text(encoding="utf-8"))
    quarters = {
        quarter: {
            "as_of": catalog["snapshots"][quarter]["as_of"],
            "edit_graph_sha256": catalog["snapshots"][quarter]["edit_graph_sha256"],
            "ptp_sha256": sha256_file(CATALOG / quarter / "ncci_ptp_synthetic.csv"),
            "mue_sha256": sha256_file(CATALOG / quarter / "ncci_mue_synthetic.csv"),
        }
        for quarter in QUARTERS
    }
    return {
        "hl7-davinci-pas-2.2.1": {
            "title": "HL7 FHIR Da Vinci Prior Authorization Support Implementation Guide",
            "publisher": "HL7 International", "revision": "2.2.1",
            "url": "http://hl7.org/fhir/us/davinci-pas", "effective": "2026-01-01",
        },
        "cms-0057-f": {
            "title": "CMS Interoperability and Prior Authorization Final Rule (CMS-0057-F)",
            "publisher": "Centers for Medicare & Medicaid Services", "revision": "final rule",
            "url": "https://www.cms.gov/files/document/cms-0057-f.pdf", "effective": "2026-01-01",
        },
        "cms-wiser-guide": {
            "title": "WISeR Model Provider and Supplier Operational Guide",
            "publisher": "CMS Innovation Center", "revision": "7.0",
            "url": "https://www.cms.gov/priorities/innovation/files/wiser-provider-supplier-guide.pdf",
            "effective": "2026-01-05",
        },
        "wiser-participant-gold-card": {
            "title": "WISeR participant gold carding program, Washington",
            "publisher": "Virtix Health", "revision": "policy/wa_wiser.toml",
            "url": "https://virtixhealth.com/wiser_model/wiser-information/gold-carding-program/",
            "effective": "2026-01-05", "sha256": sha256_file(ROOT / "policy" / "wa_wiser.toml"),
        },
        "cms-lcd-l39240": {
            "title": "Local Coverage Determination L39240, epidural steroid injections for pain management",
            "publisher": "Centers for Medicare & Medicaid Services", "revision": "L39240",
            "url": "https://www.cms.gov/medicare-coverage-database/view/lcd.aspx?lcdid=39240",
            "effective": "2026-01-01",
        },
        "cms-ncci-policy-manual-2026": {
            "title": "NCCI Policy Manual for Medicare Services, Chapter 1",
            "publisher": "Centers for Medicare & Medicaid Services", "revision": "2026",
            "url": "https://www.cms.gov/files/document/01-chapter1-ncci-medicare-policy-manual-2026-final.pdf",
            "effective": "2026-01-01",
        },
        "state-reviewer-statutes": {
            "title": "State utilization review reviewer and automation requirements",
            "publisher": "State legislatures of California, Texas and Washington",
            "revision": "policy/state_hitl.toml", "url": None, "effective": "2019-09-01",
            "sha256": sha256_file(ROOT / "policy" / "state_hitl.toml"),
        },
        "cdc-icd-10-cm-fy2027": {
            "title": "ICD-10-CM FY2027 code descriptions in tabular order",
            "publisher": "CDC National Center for Health Statistics", "revision": "FY2027",
            "effective": "2026-10-01", "expires": "2027-10-01", **cdc,
        },
        "medverify-synthetic-ncci": {
            "title": "MedVerify synthetic NCCI PTP and MUE catalogs",
            "publisher": "MedVerify", "revision": sha256_file(CATALOG / "manifest.json"),
            "url": None, "effective": "2026-07-01", "expires": "2027-01-01", "quarters": quarters,
        },
        "medverify-layer1-api": {
            "title": "MedVerify Layer 1 evaluation verifier request and response",
            "publisher": "MedVerify", "revision": "medverify.check/v1", "url": None, "effective": "2026-11-29",
        },
    }


def expected_manifest(corpus: Path = CORPUS) -> dict[str, Any]:
    clauses = load_corpus(corpus)
    known = sources()
    cited = {clause.source for clause in clauses}
    unknown = sorted(cited - set(known))
    unused = sorted(set(known) - cited)
    if unknown or unused:
        raise KnowledgeBaseError(f"clauses cite unknown sources {unknown}; sources without clauses {unused}")
    return {
        "schema": SCHEMA,
        "sources": known,
        "clauses": {
            clause.id: {
                "file": f"corpus/{clause.id}.md",
                "source": clause.source,
                "effective": clause.effective,
                "expires": clause.expires,
                "sha256": sha256_file(corpus / f"{clause.id}.md"),
            }
            for clause in clauses
        },
        "tool_schema_sha256": sha256_file(TOOL_SCHEMA),
    }


def manifest_text(corpus: Path = CORPUS) -> str:
    return json.dumps(expected_manifest(corpus), indent=2, sort_keys=True) + "\n"


def check_manifest(corpus: Path = CORPUS, manifest: Path = MANIFEST) -> None:
    if not manifest.is_file() or manifest.read_bytes() != manifest_text(corpus).encode():
        raise KnowledgeBaseError(f"{manifest.name} does not match the corpus and its sources; "
                                 "run python -m eval.kb.build manifest")


# ---------------------------------------------------------------- index


def passages(clause: Clause) -> list[str]:
    return [paragraph.replace("\n", " ").strip() for paragraph in clause.text.split("\n\n") if paragraph.strip()]


def verified_cdc_codes(path: Path = CDC_CODES) -> Path:
    expected = _ingest_constants()["codes_sha256"]
    if not path.is_file() or sha256_file(path) != expected:
        raise KnowledgeBaseError(f"{path} is missing or differs from the pinned CDC FY2027 list; "
                                 "run python scripts/prepare_eval.py layer1")
    return path


def build_index(out: Path = DEFAULT_INDEX, *, embedder: Any = None) -> str:
    """Compile the index into `out`, replacing it whole, and return its kb_id."""
    check_manifest()
    clauses = load_corpus()
    codes = verified_cdc_codes()
    if embedder is None:
        from eval.kb.embed import Embedder

        embedder = Embedder()
    import numpy as np

    chunks = []
    for clause in clauses:
        for number, passage in enumerate(passages(clause)):
            chunks.append({"chunk": f"{clause.id}#{number}", "clause": clause.id, "text": passage})
    vectors = embedder.encode([f"{c['clause']}: {c['text']}" for c in chunks])

    out.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".kb-", dir=out.parent))
    try:
        (staging / "clauses.jsonl").write_bytes(b"".join(canonical(asdict(c)) + b"\n" for c in clauses))
        (staging / "chunks.jsonl").write_bytes(b"".join(canonical(c) + b"\n" for c in chunks))
        with (staging / "embeddings.npy").open("wb") as stream:
            np.save(stream, vectors, allow_pickle=False)
        shutil.copyfile(codes, staging / "icd10cm-FY2027.txt")
        for quarter in QUARTERS:
            (staging / "edits" / quarter).mkdir(parents=True)
            for name in ("ncci_ptp_synthetic.csv", "ncci_mue_synthetic.csv"):
                shutil.copyfile(CATALOG / quarter / name, staging / "edits" / quarter / name)
        shutil.copyfile(TOOL_SCHEMA, staging / "tool_schema.json")
        shutil.copyfile(MANIFEST, staging / "manifest.json")
        files = {
            path.relative_to(staging).as_posix(): sha256_file(path)
            for path in sorted(staging.rglob("*"))
            if path.is_file()
        }
        listing = {
            "schema": INDEX_SCHEMA,
            "files": files,
            "embedding_model": embedder.revision,
            "manifest_sha256": files["manifest.json"],
        }
        kb_id = sha256_bytes(canonical(listing))
        (staging / "index.json").write_text(
            json.dumps({**listing, "kb_id": kb_id}, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
        )
        if out.exists():
            shutil.rmtree(out)
        os.replace(staging, out)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return kb_id


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    manifest_parser = commands.add_parser("manifest")
    manifest_parser.add_argument("--check", action="store_true")
    index_parser = commands.add_parser("index")
    index_parser.add_argument("--out", type=Path, default=DEFAULT_INDEX)
    args = parser.parse_args(argv)
    try:
        if args.command == "manifest":
            if args.check:
                check_manifest()
                print("knowledge base manifest is current")
            else:
                MANIFEST.write_text(manifest_text(), encoding="utf-8", newline="\n")
                print("knowledge base manifest written")
            return 0
        print(f"knowledge base index {build_index(args.out)}")
        return 0
    except (OSError, KnowledgeBaseError) as error:
        print(f"kb build: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
