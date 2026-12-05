"""The shared open-book knowledge base: one pinned corpus, index and tool schema for every arm."""

from __future__ import annotations

import csv
import json
import re
import shutil
from pathlib import Path

import pytest

from eval.kb import build
from eval.kb.build import KnowledgeBaseError, load_corpus
from eval.kb.tools import KnowledgeBase, ToolError, open_for_arm

ROOT = Path(__file__).resolve().parents[2]
JUDGMENTS = Path(__file__).with_name("data") / "kb_judgments.jsonl"
DIAGNOSTICS = ROOT / "crates" / "medverify-daemon" / "src" / "diagnostics.rs"
OPEN_BOOK = ("arm1", "arm2", "arm3b", "arm3", "arm4")
DOS = "2026-11-10"


@pytest.fixture(scope="module")
def kb() -> KnowledgeBase:
    return KnowledgeBase.open()


def daemon_clauses() -> set[str]:
    text = DIAGNOSTICS.read_text()
    block = text[text.index("vocabulary!(Clause {") :]
    return set(re.findall(r'=> "([^"]+)"', block[: block.index("});")]))


def test_manifest_pins_every_clause_and_source() -> None:
    build.check_manifest()
    manifest = json.loads(build.MANIFEST.read_text())
    clauses = load_corpus()
    assert set(manifest["clauses"]) == {c.id for c in clauses}
    for clause in clauses:
        entry = manifest["clauses"][clause.id]
        assert (entry["effective"], entry["expires"], entry["source"]) == (clause.effective, clause.expires,
                                                                           clause.source)
    sources = manifest["sources"]
    for name in ("hl7-davinci-pas-2.2.1", "cms-0057-f", "state-reviewer-statutes", "cms-wiser-guide",
                 "cms-lcd-l39240", "cdc-icd-10-cm-fy2027", "medverify-synthetic-ncci"):
        assert sources[name]["revision"] and sources[name]["effective"]
    assert sources["cdc-icd-10-cm-fy2027"]["codes"] == 74_879
    data = json.loads((ROOT / "data" / "eval" / "manifest.json").read_text())
    for quarter in ("2026q3", "2026q4"):
        pinned = sources["medverify-synthetic-ncci"]["quarters"][quarter]
        assert pinned["edit_graph_sha256"] == data["snapshots"][quarter]["edit_graph_sha256"]


def test_every_public_clause_the_daemon_cites_is_in_the_corpus() -> None:
    corpus = {clause.id for clause in load_corpus()}
    assert daemon_clauses() <= corpus


def test_every_open_book_arm_receives_the_identical_knowledge_base() -> None:
    identities = {arm: open_for_arm(arm).identity() for arm in OPEN_BOOK}  # type: ignore[union-attr]
    assert len({json.dumps(identity, sort_keys=True) for identity in identities.values()}) == 1
    assert open_for_arm("arm0") is None
    with pytest.raises(KeyError):
        open_for_arm("arm9")
    schema = json.loads(build.TOOL_SCHEMA.read_text())
    assert [tool["name"] for tool in schema["tools"]] == ["search_policy", "lookup_icd10", "lookup_edit_table"]
    assert identities["arm1"]["tool_schema_sha256"] == build.sha256_file(build.TOOL_SCHEMA)
    assert identities["arm1"]["manifest_sha256"] == build.sha256_file(build.MANIFEST)


def test_rebuilding_gives_the_same_index(tmp_path: Path, kb: KnowledgeBase) -> None:
    kb_id = build.build_index(tmp_path / "index")
    assert kb_id == kb.kb_id


@pytest.mark.parametrize("damage", ["edit", "extra", "remove", "listing"])
def test_a_changed_index_is_refused(tmp_path: Path, damage: str) -> None:
    copy = tmp_path / "index"
    shutil.copytree(build.DEFAULT_INDEX, copy)
    if damage == "edit":
        path = copy / "chunks.jsonl"
        path.write_bytes(path.read_bytes().replace(b"7 calendar days", b"9 calendar days"))
    elif damage == "extra":
        (copy / "judgments.jsonl").write_text("{}\n")
    elif damage == "remove":
        (copy / "edits" / "2026q4" / "ncci_mue_synthetic.csv").unlink()
    else:
        listing = json.loads((copy / "index.json").read_text())
        listing["embedding_model"] = "other"
        (copy / "index.json").write_text(json.dumps(listing))
    with pytest.raises(KnowledgeBaseError):
        KnowledgeBase.open(copy)


@pytest.mark.parametrize(
    "planted",
    [
        "Fact F-0123456789ab supports this request.",
        "The chart is DocumentReference/mv-doc-0123456789ab.",
        "Use task id task-esi-01 for this answer.",
        "These qrels list the relevant clauses.",
        "The gold answer is non-affirmation.",
        "Oracle trajectory follows.",
        "Schema medverify.factgraph/v1.",
    ],
)
def test_hidden_material_cannot_enter_the_corpus(tmp_path: Path, planted: str) -> None:
    corpus = tmp_path / "corpus"
    shutil.copytree(build.CORPUS, corpus)
    path = corpus / "mue-mai-1.md"
    path.write_text(path.read_text() + "\n" + planted + "\n", newline="\n")
    with pytest.raises(KnowledgeBaseError):
        load_corpus(corpus)


def test_the_corpus_holds_only_flat_clause_files(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    shutil.copytree(build.CORPUS, corpus)
    (corpus / "nested").mkdir()
    with pytest.raises(KnowledgeBaseError, match="flat"):
        load_corpus(corpus)
    shutil.rmtree(corpus / "nested")
    (corpus / "notes.txt").write_text("x")
    with pytest.raises(KnowledgeBaseError, match="flat"):
        load_corpus(corpus)


def test_retrieval_judgments_stay_outside_the_index(kb: KnowledgeBase) -> None:
    indexed = b"".join(path.read_bytes() for path in build.DEFAULT_INDEX.rglob("*") if path.is_file())
    for line in JUDGMENTS.read_text().splitlines():
        query = json.loads(line)["query"]
        assert query.encode() not in indexed
    names = {p.relative_to(build.DEFAULT_INDEX).as_posix() for p in build.DEFAULT_INDEX.rglob("*") if p.is_file()}
    assert not any("judg" in name or "qrel" in name for name in names)


def test_hybrid_search_finds_the_judged_clauses(kb: KnowledgeBase) -> None:
    misses = []
    for line in JUDGMENTS.read_text().splitlines():
        judgment = json.loads(line)
        found = [r["clause"] for r in kb.search_policy(judgment["query"], k=3)["results"]]
        if not set(found) & set(judgment["relevant"]):
            misses.append((judgment["query"], found))
    assert not misses


def test_search_is_deterministic_cited_and_dated(kb: KnowledgeBase) -> None:
    query = "partial affirmation of request lines"
    first = kb.call("search_policy", {"query": query, "k": 5})
    assert first == kb.call("search_policy", {"query": query, "k": 5})
    top = first["results"][0]
    assert top["clause"] == "wiser-guide-4.1.3" and top["effective"] == "2026-04-01"
    assert top["citation"]["section"] == "4.1.3" and top["citation"]["url"].startswith("https://www.cms.gov/")
    before = kb.call("search_policy", {"query": query, "k": 10, "as_of": "2026-03-31"})
    assert "wiser-guide-4.1.3" not in [r["clause"] for r in before["results"]]
    q3 = [r["clause"] for r in kb.search_policy("synthetic edit catalog", k=10, as_of="2026-08-01")["results"]]
    assert "medverify-synthetic-ncci-2026q3" in q3 and "medverify-synthetic-ncci-2026q4" not in q3


@pytest.mark.parametrize(
    ("code", "valid", "reason"),
    [
        ("M54.16", True, None),
        ("M5416", True, None),
        ("M23.221", True, None),
        ("M54.1", False, "a category header, not a complete code"),
        ("m54.16", False, "codes are upper case"),
        ("M541.6", False, "the dot belongs after the third character"),
        ("Z99.999", False, "not in the FY2027 release"),
        ("12345", False, "not an ICD-10-CM code"),
    ],
)
def test_icd10_lookup_is_exact(kb: KnowledgeBase, code: str, valid: bool, reason: str | None) -> None:
    result = kb.call("lookup_icd10", {"code": code, "date_of_service": DOS})
    assert result["valid"] is valid
    assert result.get("reason") == reason
    assert result["release"] == "FY2027" and result["citation"]["clause"] == "cdc-icd-10-cm-fy2027"
    if valid:
        assert result["description"]


def test_icd10_lookup_is_version_aware(kb: KnowledgeBase) -> None:
    for day in ("2026-09-30", "2027-10-01"):
        with pytest.raises(ToolError, match="no ICD-10-CM release"):
            kb.call("lookup_icd10", {"code": "M54.16", "date_of_service": day})


def first_changed_pair() -> tuple[str, str, str, str]:
    """A practitioner pair whose Q3 indicator is replaced in Q4."""
    def rows(quarter: str) -> list[dict[str, str]]:
        with (ROOT / "data" / "eval" / quarter / "ncci_ptp_synthetic.csv").open(newline="") as f:
            return [r for r in csv.DictReader(f) if r["setting"] == "practitioner"]

    q4 = rows("2026q4")
    for row in q4:
        if row["effective"] == "2026-10-01" and row["prior_1996"] == "0":
            older = [r for r in q4 if (r["col1"], r["col2"]) == (row["col1"], row["col2"])
                     and r["end_exclusive"] == "2026-10-01"]
            if older and older[0]["ccmi"] != row["ccmi"]:
                return row["col1"], row["col2"], older[0]["ccmi"], row["ccmi"]
    raise AssertionError("no re-indicated pair in the Q4 catalog")


def test_edit_lookup_answers_from_the_quarter_in_force(kb: KnowledgeBase) -> None:
    one, two, before, after = first_changed_pair()
    arguments = {"code": one, "other_code": two, "setting": "practitioner"}
    q3 = kb.call("lookup_edit_table", {**arguments, "date_of_service": "2026-09-15"})
    q4 = kb.call("lookup_edit_table", {**arguments, "date_of_service": "2026-10-15"})
    assert (q3["quarter"], q4["quarter"]) == ("2026q3", "2026q4")
    assert [p["modifier_indicator"] for p in q3["ptp"]] == [int(before)]
    assert [p["modifier_indicator"] for p in q4["ptp"]] == [int(after)]
    assert {m["code"] for m in q4["mue"]} == {one, two}
    assert q4["citation"]["clause"] == "medverify-synthetic-ncci-2026q4"
    with pytest.raises(ToolError, match="no synthetic edit quarter"):
        kb.call("lookup_edit_table", {**arguments, "date_of_service": "2027-01-04"})


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("search_policy", {}),
        ("search_policy", {"query": "x", "k": 0}),
        ("search_policy", {"query": "x", "task": "t-1"}),
        ("lookup_edit_table", {"code": "99213", "setting": "practitioner", "date_of_service": DOS}),
        ("lookup_edit_table", {"code": "Y9010", "setting": "inpatient", "date_of_service": DOS}),
        ("lookup_icd10", {"code": "M54.16", "date_of_service": "11/10/2026"}),
        ("fetch_chart", {"patient": "x"}),
    ],
)
def test_tool_arguments_are_validated(kb: KnowledgeBase, name: str, arguments: dict[str, object]) -> None:
    with pytest.raises(ToolError):
        kb.call(name, arguments)
