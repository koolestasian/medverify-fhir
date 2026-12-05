"""Build the evaluation inputs.

    python scripts/prepare_eval.py catalog [--check]
    python scripts/prepare_eval.py layer1
    python scripts/prepare_eval.py auditor

`catalog` writes the frozen 2026 Q3 and Q4 synthetic NCCI snapshots, the clinical label set and
the rejection fixtures under data/eval/, or with --check confirms the checked-in files match.
`layer1` validates (or fetches) the CDC FY2027 ICD-10-CM list, compiles it into the ignored
cache, checks the catalog, and compiles both quarters one after the other.
`auditor` runs `layer1`, then fetches the pinned model weights, compiles the open-book
knowledge base, renders the fixture episodes, provisions the disposable FHIR sandbox with
their overlays, and installs Harbor and the Layer 2 auditor image.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
EVAL = DATA / "eval"
CACHE = ROOT / ".cache" / "eval" / "layer1"
CDC_CODES = ROOT / ".cache" / "data" / "icd10" / "icd10cm-codes-FY2027.txt"
OPAQUE_LABELS = DATA / "procedures_synthetic.csv"
CLINICAL_LABELS = EVAL / "procedures_clinical.csv"
SEED = "medverify-eval-2026"
QUARTERS = {"2026q3": "2026-07-01", "2026q4": "2026-10-01"}
Q4_START = QUARTERS["2026q4"]
SETTINGS = ("practitioner", "hospital", "dme")
PTP_HEADER = ["col1", "col2", "setting", "effective", "end_exclusive", "ccmi", "prior_1996"]
MUE_HEADER = ["code", "setting", "effective", "end_exclusive", "max_units", "mai"]
AUTHORSHIP = (
    "The clinical descriptions were written for MedVerify in plain language. They are not "
    "copied or adapted from AMA CPT descriptors, and the Y9001-Y9120 keys are synthetic aliases "
    "that match no real procedure code."
)


@dataclass(frozen=True)
class Procedure:
    code: str
    family: str
    tier: int
    label: str


# Tiers: 3 comprehensive, 2 therapeutic, 1 diagnostic or simple, 0 component. Y9001-Y9017 follow
# the WISeR categories in policy/wa_wiser.toml: Y9016 is the imaging guidance associated with the
# epidural injection Y9010, and Y9017 the plate fixation associated with cervical fusion Y9011.
PROCEDURES = [
    Procedure("Y9001", "knee", 3, "Arthroscopic knee surgery with partial removal of a torn meniscus"),
    Procedure("Y9002", "spine_injection", 3, "Radiofrequency ablation of the sensory nerves to one lumbar facet joint"),
    Procedure("Y9003", "neuromodulation", 3, "Implantation of a vagus nerve stimulator electrode and pulse generator"),
    Procedure("Y9004", "neuromodulation", 3, "Transvenous implantation of a phrenic nerve stimulation system for central sleep apnea"),
    Procedure("Y9005", "neuromodulation", 3, "Percutaneous implantation of a peripheral nerve stimulator electrode for chronic pain"),
    Procedure("Y9006", "pelvic", 3, "Implantation of an artificial urinary sphincter for stress incontinence"),
    Procedure("Y9007", "neuromodulation", 3, "Implantation of a sacral nerve stimulator electrode for urinary urge incontinence"),
    Procedure("Y9008", "pelvic", 3, "Insertion of an inflatable penile prosthesis for erectile dysfunction"),
    Procedure("Y9009", "spine_surgery", 3, "Percutaneous vertebral augmentation with cement for one compressed vertebral body"),
    Procedure("Y9010", "spine_injection", 2, "Transforaminal epidural steroid injection at one lumbar level"),
    Procedure("Y9011", "spine_surgery", 3, "Anterior cervical discectomy with interbody fusion at one level"),
    Procedure("Y9012", "neuromodulation", 3, "Implantation of a hypoglossal nerve stimulator with a breathing sensor for obstructive sleep apnea"),
    Procedure("Y9013", "wound", 3, "Application of a skin substitute graft to a chronic leg ulcer, first 25 square centimeters"),
    Procedure("Y9014", "neuromodulation", 3, "Stereotactic implantation of deep brain stimulation electrodes"),
    Procedure("Y9015", "spine_surgery", 3, "Percutaneous image-guided lumbar decompression of a thickened ligamentum flavum"),
    Procedure("Y9016", "spine_injection", 0, "Fluoroscopic guidance with contrast confirmation for a spinal needle procedure"),
    Procedure("Y9017", "spine_surgery", 2, "Anterior plate fixation spanning two or three cervical vertebrae"),
    Procedure("Y9018", "knee", 3, "Arthroscopic reconstruction of the anterior cruciate ligament with a tendon graft"),
    Procedure("Y9019", "knee", 2, "Arthroscopic smoothing of damaged knee cartilage with removal of loose fragments"),
    Procedure("Y9020", "knee", 2, "Arthroscopic removal of inflamed synovial lining from one knee compartment"),
    Procedure("Y9021", "knee", 1, "Diagnostic arthroscopic inspection of the knee without repair"),
    Procedure("Y9022", "knee", 1, "Needle aspiration of fluid from the knee joint"),
    Procedure("Y9023", "knee", 1, "Corticosteroid injection into the knee joint"),
    Procedure("Y9024", "knee", 0, "Ultrasound guidance for needle placement into a joint"),
    Procedure("Y9025", "knee", 2, "Arthroscopic release of a tight lateral patellar retinaculum"),
    Procedure("Y9026", "knee", 0, "Application of a long-leg splint after knee surgery"),
    Procedure("Y9027", "spine_injection", 1, "Diagnostic anesthetic block of the nerves to one lumbar facet joint"),
    Procedure("Y9028", "spine_injection", 2, "Interlaminar epidural steroid injection in the cervical or thoracic spine"),
    Procedure("Y9029", "spine_injection", 1, "Sacroiliac joint injection of anesthetic or steroid"),
    Procedure("Y9030", "spine_injection", 1, "Trigger point injection into one or two muscle groups"),
    Procedure("Y9031", "spine_injection", 0, "Local anesthetic infiltration at a needle entry site"),
    Procedure("Y9032", "spine_injection", 2, "Caudal epidural steroid injection through the sacral hiatus"),
    Procedure("Y9033", "spine_injection", 1, "Anesthetic block of a single peripheral nerve for pain"),
    Procedure("Y9034", "neuromodulation", 2, "Revision or removal of an implanted neurostimulator electrode"),
    Procedure("Y9035", "neuromodulation", 2, "Replacement of an implanted neurostimulator pulse generator"),
    Procedure("Y9036", "neuromodulation", 0, "Electronic analysis and programming of an implanted neurostimulator"),
    Procedure("Y9037", "neuromodulation", 0, "Intraoperative nerve monitoring during device placement"),
    Procedure("Y9038", "pelvic", 3, "Midurethral sling placement for female stress urinary incontinence"),
    Procedure("Y9039", "pelvic", 2, "Transurethral injection of a bulking agent for urinary incontinence"),
    Procedure("Y9040", "pelvic", 2, "Removal and replacement of components of an inflatable penile prosthesis"),
    Procedure("Y9041", "pelvic", 1, "Diagnostic cystourethroscopy"),
    Procedure("Y9042", "pelvic", 1, "Multichannel urodynamic study of bladder filling and voiding pressures"),
    Procedure("Y9043", "pelvic", 1, "Electronic measurement of urine flow rate"),
    Procedure("Y9044", "pelvic", 0, "Bladder ultrasound measurement of post-void residual urine"),
    Procedure("Y9045", "pelvic", 0, "Insertion of a temporary indwelling bladder catheter"),
    Procedure("Y9046", "spine_surgery", 3, "Posterior lumbar laminectomy with nerve root decompression at one level"),
    Procedure("Y9047", "spine_surgery", 2, "Placement of a structural interbody spacer between two vertebral bodies"),
    Procedure("Y9048", "spine_surgery", 2, "Harvest of bone graft from the patient's iliac crest through a separate incision"),
    Procedure("Y9049", "spine_surgery", 1, "Percutaneous needle biopsy of a vertebral body"),
    Procedure("Y9050", "spine_surgery", 0, "Placement of donor bone chips to promote spinal fusion"),
    Procedure("Y9051", "spine_surgery", 0, "Fluoroscopic confirmation of the operative spinal level"),
    Procedure("Y9052", "wound", 3, "Split-thickness skin graft from the patient's own skin to the trunk or legs, first 100 square centimeters"),
    Procedure("Y9053", "wound", 2, "Excisional debridement of skin, subcutaneous tissue and muscle from a wound"),
    Procedure("Y9054", "wound", 2, "Negative pressure wound therapy with a durable pump for a wound over 50 square centimeters"),
    Procedure("Y9055", "wound", 1, "Selective removal of devitalized wound tissue without anesthesia"),
    Procedure("Y9056", "wound", 1, "Application of a multilayer compression wrap below the knee"),
    Procedure("Y9057", "wound", 1, "Wound irrigation and cleansing with a topical dressing"),
    Procedure("Y9058", "wound", 1, "Paring of a single thickened skin callus"),
    Procedure("Y9059", "wound", 0, "Topical anesthetic application before wound care"),
    Procedure("Y9060", "wound", 0, "Dressing change on a small superficial wound"),
    Procedure("Y9061", "cardiac", 3, "Left heart catheterization with coronary artery angiography"),
    Procedure("Y9062", "cardiac", 3, "Transesophageal echocardiogram with image acquisition and interpretation"),
    Procedure("Y9063", "cardiac", 2, "Complete transthoracic echocardiogram with spectral and color Doppler"),
    Procedure("Y9064", "cardiac", 2, "Exercise treadmill stress test with continuous electrocardiographic monitoring"),
    Procedure("Y9065", "cardiac", 1, "Limited transthoracic echocardiogram for a focused clinical question"),
    Procedure("Y9066", "cardiac", 1, "Twelve-lead electrocardiogram with interpretation and report"),
    Procedure("Y9067", "cardiac", 1, "Ambulatory heart rhythm recording for up to 48 hours"),
    Procedure("Y9068", "cardiac", 0, "Heart rhythm strip recording with interpretation"),
    Procedure("Y9069", "cardiac", 0, "Arterial puncture to sample blood gases"),
    Procedure("Y9070", "cardiac", 0, "Injection of an ultrasound contrast agent during cardiac imaging"),
    Procedure("Y9071", "endoscopy", 3, "Colonoscopy with snare removal of one or more polyps"),
    Procedure("Y9072", "endoscopy", 3, "Upper endoscopy with balloon dilation of a narrowed esophagus"),
    Procedure("Y9073", "endoscopy", 2, "Colonoscopy with cold forceps biopsy"),
    Procedure("Y9074", "endoscopy", 2, "Upper endoscopy with biopsy of the stomach or esophagus"),
    Procedure("Y9075", "endoscopy", 1, "Diagnostic colonoscopy with inspection only"),
    Procedure("Y9076", "endoscopy", 1, "Diagnostic upper endoscopy with inspection only"),
    Procedure("Y9077", "endoscopy", 1, "Flexible sigmoidoscopy with inspection only"),
    Procedure("Y9078", "endoscopy", 0, "Submucosal injection of an ink marker during endoscopy"),
    Procedure("Y9079", "endoscopy", 0, "Clip placement to control minor bleeding during endoscopy"),
    Procedure("Y9080", "endoscopy", 0, "Endoscopic washing and suction of retained bowel contents"),
    Procedure("Y9081", "eye", 3, "Routine cataract extraction with insertion of an intraocular lens"),
    Procedure("Y9082", "eye", 3, "Complex cataract extraction with intraocular lens insertion and an iris expansion device"),
    Procedure("Y9083", "eye", 2, "Laser opening of a clouded posterior lens capsule"),
    Procedure("Y9084", "eye", 2, "Laser iridotomy for narrow-angle glaucoma"),
    Procedure("Y9085", "eye", 1, "Intravitreal injection of medication"),
    Procedure("Y9086", "eye", 1, "Subconjunctival injection of medication"),
    Procedure("Y9087", "eye", 1, "Anterior chamber paracentesis to lower eye pressure"),
    Procedure("Y9088", "eye", 0, "Retrobulbar injection of local anesthetic"),
    Procedure("Y9089", "eye", 0, "Irrigation of the eye surface"),
    Procedure("Y9090", "eye", 0, "Optical biometry to calculate intraocular lens power"),
    Procedure("Y9091", "skin", 3, "Excision of a malignant skin lesion on the trunk with margins, 2.1 to 3.0 centimeters"),
    Procedure("Y9092", "skin", 3, "Microscopically controlled excision of a skin cancer on the head or neck, first stage"),
    Procedure("Y9093", "skin", 2, "Excision of a benign skin lesion on the arm, 1.1 to 2.0 centimeters"),
    Procedure("Y9094", "skin", 2, "Layered closure of a wound, 2.6 to 7.5 centimeters"),
    Procedure("Y9095", "skin", 1, "Shave removal of a raised skin lesion"),
    Procedure("Y9096", "skin", 1, "Punch biopsy of one skin lesion"),
    Procedure("Y9097", "skin", 1, "Freezing destruction of up to 14 precancerous skin lesions"),
    Procedure("Y9098", "skin", 0, "Single-layer repair of a superficial wound up to 2.5 centimeters"),
    Procedure("Y9099", "skin", 0, "Incision and drainage of a simple skin abscess"),
    Procedure("Y9100", "skin", 0, "Chemical cautery to stop bleeding at a biopsy site"),
    Procedure("Y9101", "ent", 3, "Endoscopic sinus surgery with enlargement of the maxillary sinus opening"),
    Procedure("Y9102", "ent", 3, "Septoplasty with removal of deviated septal cartilage"),
    Procedure("Y9103", "ent", 2, "Balloon dilation of the maxillary sinus opening"),
    Procedure("Y9104", "ent", 2, "Radiofrequency reduction of the inferior nasal turbinates"),
    Procedure("Y9105", "ent", 1, "Diagnostic nasal endoscopy"),
    Procedure("Y9106", "ent", 1, "Flexible laryngoscopy with inspection only"),
    Procedure("Y9107", "ent", 1, "Instrument removal of impacted ear wax"),
    Procedure("Y9108", "ent", 0, "Topical decongestant and anesthetic applied to the nasal lining"),
    Procedure("Y9109", "ent", 0, "Placement of absorbable nasal packing"),
    Procedure("Y9110", "ent", 0, "Control of a simple front-of-nose bleed"),
    Procedure("Y9111", "ancillary", 0, "Moderate sedation given by the physician performing the procedure, first 15 minutes"),
    Procedure("Y9112", "ancillary", 0, "Insertion of a peripheral intravenous catheter"),
    Procedure("Y9113", "ancillary", 0, "Venous blood draw by needle"),
    Procedure("Y9114", "ancillary", 0, "Intravenous push of a single medication"),
    Procedure("Y9115", "ancillary", 0, "Intramuscular or subcutaneous therapeutic injection"),
    Procedure("Y9116", "ancillary", 0, "Continuous pulse oximetry during a procedure"),
    Procedure("Y9117", "ancillary", 0, "Point-of-care blood glucose test"),
    Procedure("Y9118", "ancillary", 0, "Intravenous hydration infusion, first hour"),
    Procedure("Y9119", "ancillary", 0, "Surgical site dressing applied at the end of a procedure"),
    Procedure("Y9120", "ancillary", 0, "Single-use sterile procedure tray"),
]
BY_CODE = {procedure.code: procedure for procedure in PROCEDURES}
# Components a therapeutic (tier 2) procedure includes from the ancillary group.
TIER2_ANCILLARIES = ("Y9111", "Y9112", "Y9113", "Y9114", "Y9115")
EFFECTIVE_DATES = (
    "1996-01-01", "2008-01-01", "2012-04-01", "2016-10-01", "2020-01-01",
    "2024-07-01", "2026-01-01", "2026-04-01", "2026-07-01",
)


def mix(*parts: str) -> int:
    digest = hashlib.sha256(":".join((SEED, *parts)).encode()).digest()
    return int.from_bytes(digest[:8], "big")


def base_pairs() -> list[tuple[str, str]]:
    """Comprehensive-to-component and mutually exclusive pairs, plus ancillary bundling."""
    pairs: set[tuple[str, str]] = set()
    for one in PROCEDURES:
        if one.family == "ancillary":
            continue
        for two in PROCEDURES:
            if two.family == one.family and one.tier > two.tier:
                pairs.add((one.code, two.code))
        if one.tier == 3:
            pairs.update((one.code, code) for code in BY_CODE if BY_CODE[code].family == "ancillary")
        elif one.tier == 2:
            pairs.update((one.code, code) for code in TIER2_ANCILLARIES)
    return sorted(pairs)


def q4_additions(existing: set[tuple[str, str]]) -> list[tuple[str, str]]:
    """New bundling in Q4: nerve monitoring into spine surgery, imaging guidance into percutaneous
    spine procedures, and needle-site anesthesia into knee procedures."""
    added = {
        (p.code, "Y9037") for p in PROCEDURES if p.family == "spine_surgery" and p.tier >= 2
    }
    added |= {("Y9009", "Y9016"), ("Y9015", "Y9016")}
    added |= {(p.code, "Y9031") for p in PROCEDURES if p.family == "knee" and p.tier >= 2}
    return sorted(added - existing)


Row = list[str]


def ptp_rows() -> dict[str, list[Row]]:
    pairs = base_pairs()
    existing = set(pairs)
    q3: list[Row] = []
    q4: list[Row] = []
    for one, two in pairs:
        h = mix("ptp", one, two)
        effective = EFFECTIVE_DATES[h % len(EFFECTIVE_DATES)]
        prior = "1" if effective == "1996-01-01" else "0"
        component = BY_CODE[two].tier == 0
        ccmi = 0 if component else 1
        if h % 7 == 0:
            ccmi = 1 - ccmi
        settings = {"practitioner": ccmi}
        if BY_CODE[one].tier >= 2:
            # Setting-dependent indicator for some facility pairs.
            settings["hospital"] = 1 - ccmi if h % 9 == 0 else ccmi
        retired = h % 17 == 1
        reversed_pair = (
            not retired
            and h % 29 == 2
            and BY_CODE[one].family == BY_CODE[two].family
            and (two, one) not in existing
        )
        changed = not retired and not reversed_pair and h % 19 == 3
        for setting, indicator in settings.items():
            row = [one, two, setting, effective, "", str(indicator), prior]
            q3.append(row)
            if retired or reversed_pair:
                q4.append(row[:4] + [Q4_START] + row[5:])
            elif changed:
                q4.append(row[:4] + [Q4_START] + row[5:])
                q4.append([one, two, setting, Q4_START, "", str(1 - indicator), "0"])
            else:
                q4.append(row)
            if reversed_pair:
                q4.append([two, one, setting, Q4_START, "", str(indicator), "0"])
    # Edits deleted retroactively on their effective date carry indicator 9.
    for one, two in [("Y9061", "Y9075"), ("Y9081", "Y9105"), ("Y9101", "Y9086")]:
        row = [one, two, "practitioner", "2026-04-01", "2026-04-01", "9", "0"]
        assert (one, two) not in existing
        q3.append(row)
        q4.append(row)
    for one, two in q4_additions(existing):
        for setting in ("practitioner", "hospital"):
            q4.append([one, two, setting, Q4_START, "", "0", "0"])
    return {"2026q3": sorted(q3), "2026q4": sorted(q4)}


def mue_rows() -> dict[str, list[Row]]:
    q3: list[Row] = []
    q4: list[Row] = []
    for index, procedure in enumerate(PROCEDURES):
        for setting_index, setting in enumerate(SETTINGS):
            h = mix("mue", procedure.code, setting)
            mai = 1 + (index + setting_index) % 3
            units = {3: 1, 2: 2, 1: 3, 0: 4}[procedure.tier]
            start = "2024-01-01"
            if h % 11 == 0:
                q3.append([procedure.code, setting, start, "2026-07-01", str(units + 1), str(mai)])
                q4.append(q3[-1])
                start = "2026-07-01"
            current = [procedure.code, setting, start, "", str(units), str(mai)]
            q3.append(current)
            if h % 13 == 5:
                q4.append(current[:3] + [Q4_START] + current[4:])
                new_mai = mai if h % 2 else 1 + mai % 3
                q4.append([procedure.code, setting, Q4_START, "", str(units + 1), str(new_mai)])
            else:
                q4.append(current)
    return {"2026q3": sorted(q3), "2026q4": sorted(q4)}


def csv_text(header: list[str], rows: list[Row]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(rows)
    return out.getvalue()


def edit_graph_sha256(ptp: list[Row], mue: list[Row]) -> str:
    """Identifies the edits alone; labels never enter it."""
    lines = ["ptp:" + "|".join(row) for row in sorted(ptp)]
    lines += ["mue:" + "|".join(row) for row in sorted(mue)]
    return hashlib.sha256(("\n".join(lines) + "\n").encode()).hexdigest()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


REJECTIONS = {
    # One practitioner pair stated twice for overlapping dates with different indicators.
    "ptp_overlap": (
        [
            ["Y9001", "Y9021", "practitioner", "2026-01-01", "", "0", "0"],
            ["Y9001", "Y9021", "practitioner", "2026-07-01", "2027-01-01", "1", "0"],
        ],
        [["Y9001", "practitioner", "2024-01-01", "", "1", "2"]],
    ),
    # One code and setting with two unit limits in force on the same days.
    "mue_overlap": (
        [["Y9010", "Y9016", "practitioner", "2026-01-01", "", "0", "0"]],
        [
            ["Y9010", "hospital", "2024-01-01", "", "2", "3"],
            ["Y9010", "hospital", "2026-07-01", "2026-10-01", "1", "3"],
        ],
    ),
}


def catalog_files() -> dict[Path, str]:
    files: dict[Path, str] = {}
    clinical = csv_text(["code", "label"], [[p.code, p.label] for p in PROCEDURES])
    files[CLINICAL_LABELS] = clinical
    ptp = ptp_rows()
    mue = mue_rows()
    snapshots = {}
    for quarter, as_of in QUARTERS.items():
        files[EVAL / quarter / "ncci_ptp_synthetic.csv"] = csv_text(PTP_HEADER, ptp[quarter])
        files[EVAL / quarter / "ncci_mue_synthetic.csv"] = csv_text(MUE_HEADER, mue[quarter])
        snapshots[quarter] = {
            "as_of": as_of,
            "ptp_rows": len(ptp[quarter]),
            "ptp_distinct_ordered_pairs": len({(r[0], r[1]) for r in ptp[quarter]}),
            "mue_rows": len(mue[quarter]),
            "edit_graph_sha256": edit_graph_sha256(ptp[quarter], mue[quarter]),
        }
    for name, (ptp_fixture, mue_fixture) in REJECTIONS.items():
        files[EVAL / "rejection" / name / "ncci_ptp_synthetic.csv"] = csv_text(PTP_HEADER, ptp_fixture)
        files[EVAL / "rejection" / name / "ncci_mue_synthetic.csv"] = csv_text(MUE_HEADER, mue_fixture)
    manifest = {
        "generator": "scripts/prepare_eval.py catalog",
        "seed": SEED,
        "authorship": AUTHORSHIP,
        "label_sets": {
            "opaque": {
                "file": "data/procedures_synthetic.csv",
                "sha256": sha256(OPAQUE_LABELS.read_bytes()),
            },
            "clinical": {
                "file": "data/eval/procedures_clinical.csv",
                "sha256": sha256(clinical.encode()),
            },
        },
        "snapshots": snapshots,
        "rejection_fixtures": sorted(REJECTIONS),
    }
    files[EVAL / "manifest.json"] = json.dumps(manifest, indent=2) + "\n"
    return files


LABEL_RULES = (
    (re.compile(r"\b\d{5}\b|\b[A-VX-Z]\d{4}\b|\bY9[0-9]{3}\b"), "procedure code in a label"),
    (re.compile(r"\bCPT\b|\bAMA\b|American Medical Association", re.IGNORECASE), "CPT reference"),
    (re.compile(r";"), "CPT-style semicolon"),
    (re.compile(r"[^\x20-\x7e]"), "non-ASCII character"),
)


def scan_labels(path: Path) -> list[str]:
    """Problems in a label set: keys other than Y9001-Y9120 in order, empty, repeated or long
    labels, and text that looks like a licensed descriptor or a code."""
    with path.open(newline="", encoding="utf-8") as stream:
        rows = list(csv.reader(stream))
    problems = []
    if rows[0] != ["code", "label"]:
        problems.append(f"{path.name}: unexpected header")
    keys = [row[0] for row in rows[1:]]
    if keys != [f"Y{n}" for n in range(9001, 9121)]:
        problems.append(f"{path.name}: keys are not Y9001-Y9120 in order")
    labels = [row[1] for row in rows[1:]]
    if len(set(labels)) != len(labels):
        problems.append(f"{path.name}: repeated labels")
    for key, label in zip(keys, labels):
        if not label.strip() or len(label) > 120:
            problems.append(f"{path.name}:{key}: empty or long label")
        for pattern, rule in LABEL_RULES:
            if pattern.search(label):
                problems.append(f"{path.name}:{key}: {rule}")
    return problems


def catalog(check: bool) -> int:
    stale = []
    for path, text in catalog_files().items():
        if check:
            if not path.is_file() or path.read_bytes() != text.encode():
                stale.append(path.relative_to(ROOT).as_posix())
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode())
    problems = scan_labels(OPAQUE_LABELS) + scan_labels(CLINICAL_LABELS)
    for problem in problems:
        print(f"label scan: {problem}", file=sys.stderr)
    for path_name in stale:
        print(f"stale evaluation file: {path_name}", file=sys.stderr)
    if stale or problems:
        return 1
    print("evaluation catalog is current" if check else "evaluation catalog written")
    return 0


def cdc_codes() -> Path:
    """The verified CDC code list, fetched when missing or different from the pinned release."""
    # Load the ingest module alone: preparation must not need the compiled extension that the
    # medverify package imports.
    spec = importlib.util.spec_from_file_location("medverify_ingest", ROOT / "python" / "medverify" / "ingest.py")
    if spec is None or spec.loader is None:
        raise ValueError("cannot load python/medverify/ingest.py")
    ingest = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ingest)
    codes_sha256: str = ingest.CODES_SHA256

    def verified() -> bool:
        if not CDC_CODES.is_file():
            return False
        with CDC_CODES.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest() == codes_sha256

    if not verified():
        ingest.ingest_icd10(CDC_CODES.parent)
        if not verified():
            raise ValueError("CDC code list differs from the pinned FY2027 release")
    return CDC_CODES


def index_binary() -> Path:
    subprocess.run(
        ["cargo", "build", "--locked", "--release", "-p", "medverify-core", "--bin", "medverify-index"],
        cwd=ROOT,
        check=True,
    )
    name = "medverify-index.exe" if os.name == "nt" else "medverify-index"
    target = Path(os.environ.get("CARGO_TARGET_DIR", ROOT / "target"))
    return (target if target.is_absolute() else ROOT / target) / "release" / name


def layer1() -> int:
    source = cdc_codes()
    if catalog(check=True):
        return 1
    binary = index_binary()
    CACHE.mkdir(parents=True, exist_ok=True)
    icd10 = CACHE / "icd10cm-FY2027.bin"
    subprocess.run(
        [binary, "icd10", "--source", source, "--release", "FY2027", "--out", icd10],
        cwd=ROOT,
        check=True,
    )
    outputs: dict[str, str] = {icd10.name: sha256(icd10.read_bytes())}
    pins: dict[str, dict[str, str]] = json.loads((EVAL / "index_pins.json").read_text())
    for quarter in QUARTERS:
        out = CACHE / quarter
        if out.exists():
            shutil.rmtree(out)
        subprocess.run(
            [
                binary, "synthetic", "--data", EVAL / quarter,
                "--procedures", OPAQUE_LABELS, "--out", out,
            ],
            cwd=ROOT,
            check=True,
        )
        for name in ("ncci_ptp.bin", "ncci_mue.bin"):
            digest = sha256((out / name).read_bytes())
            # The daemon serves only these pinned bytes for the quarter.
            if digest != pins[quarter][name.removesuffix(".bin")]:
                raise ValueError(f"{quarter}/{name} differs from data/eval/index_pins.json")
            outputs[f"{quarter}/{name}"] = digest
    (CACHE / "manifest.json").write_text(json.dumps(outputs, indent=2, sort_keys=True) + "\n")
    print(f"layer1 inputs ready in {CACHE.relative_to(ROOT).as_posix()}")
    return 0


AUDITOR = ROOT / ".cache" / "eval" / "auditor"
EPISODE = "2026-11-02T17:00:00Z"
# Fixture episodes for the V3-B tests, independent of pilot task authoring.
FIXTURE_EPISODES = ((101, "lumbar_esi"), (102, "knee_arthroscopy"))


def auditor() -> int:
    if layer1():
        return 1
    sys.path.insert(0, str(ROOT))
    from eval import sandbox
    from eval.auditor import harbor
    from eval.kb.build import build_index, check_manifest
    from eval.models import fetch, load_pins
    from eval.render_fhir import build_episode

    check_manifest()
    models = {key: fetch(pin) for key, pin in load_pins().items()}
    print("pinned models verified")
    kb_id = build_index()
    print(f"knowledge base {kb_id}")
    overlays = []
    for seed, scenario in FIXTURE_EPISODES:
        episode = build_episode(seed, EPISODE, scenario=scenario)
        for folder, data in (("graphs", episode.graph.canonical()),
                             ("overlays", json.dumps(episode.bundle, sort_keys=True).encode())):
            (AUDITOR / folder).mkdir(parents=True, exist_ok=True)
            (AUDITOR / folder / f"{scenario}-{seed}.json").write_bytes(data)
        overlays.append(AUDITOR / "overlays" / f"{scenario}-{seed}.json")
    record = sandbox.provision(overlays)
    print(f"sandbox {sandbox.PROJECT} fingerprint {record['fingerprint']}")
    version = harbor.provision_harbor()
    image = harbor.build_auditor_image(AUDITOR / "image-context", models["nli"])
    gateway = harbor.build_gateway_image(AUDITOR / "gateway-context", CACHE)
    summary = {"kb_id": kb_id, "models": {k: p.revision for k, p in load_pins().items()},
               "sandbox": {"project": sandbox.PROJECT, "fingerprint": record["fingerprint"]},
               "harbor": version, "auditor_image": image, "gateway_image": gateway}
    (AUDITOR / "manifest.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    print(f"auditor inputs ready in {AUDITOR.relative_to(ROOT).as_posix()}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    catalog_parser = commands.add_parser("catalog")
    catalog_parser.add_argument("--check", action="store_true")
    commands.add_parser("layer1")
    commands.add_parser("auditor")
    args = parser.parse_args(argv)
    try:
        if args.command == "catalog":
            return catalog(args.check)
        if args.command == "auditor":
            return auditor()
        return layer1()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"prepare_eval: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
