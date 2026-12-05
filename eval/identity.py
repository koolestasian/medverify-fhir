"""The Layer 1 identity a trusted runner pins for the auditor, derived without the daemon.

The auditor accepts a receipt only when its index digest, policy digest, engine build,
quarter and diagnostic level equal these pins. Each value is recomputed here from the same
inputs the daemon uses, never read back from a receipt, so a substituted daemon, table or
policy is caught offline:

- index_digest: SHA-256 of "MedVerify eval index bundle v2", a zero byte, then the quarter's
  compiled PTP and MUE indexes and the ICD-10-CM set, each preceded by its length as an
  unsigned 64-bit big-endian integer;
- policy_digest: the same framing after "MedVerify eval policy bundle v2" over the bundled
  WISeR, state reviewer and CMS service classification tables;
- engine_build: what crates/medverify-daemon/build.rs records, the package version, target,
  profile and the SHA-256 of the verifier's sources with CRLF line endings normalized.
"""

from __future__ import annotations

import hashlib
import json
import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
LAYER1 = ROOT / ".cache" / "eval" / "layer1"
POLICY_FILES = ("policy/wa_wiser.toml", "policy/state_hitl.toml", "policy/cms_service_kinds.toml")
BUILD_INPUTS = (
    "Cargo.lock",
    "Cargo.toml",
    "crates/medverify-core/Cargo.toml",
    "crates/medverify-core/src",
    "crates/medverify-daemon/Cargo.toml",
    "crates/medverify-daemon/build.rs",
    "crates/medverify-daemon/src",
    "data/eval/index_pins.json",
    "policy",
)
DOMAINS = ("cms_timeline", "ncci", "pas", "state_reviewer", "wiser")


def framed(domain: bytes, parts: list[bytes]) -> str:
    digest = hashlib.sha256(domain)
    for part in parts:
        digest.update(len(part).to_bytes(8, "big"))
        digest.update(part)
    return digest.hexdigest()


def index_digest(quarter: str, layer1: Path = LAYER1) -> str:
    parts = [(layer1 / quarter / "ncci_ptp.bin").read_bytes(), (layer1 / quarter / "ncci_mue.bin").read_bytes(),
             (layer1 / "icd10cm-FY2027.bin").read_bytes()]
    return framed(b"MedVerify eval index bundle v2\x00", parts)


def policy_digest(root: Path = ROOT) -> str:
    return framed(b"MedVerify eval policy bundle v2\x00", [(root / name).read_bytes() for name in POLICY_FILES])


def _collect(path: Path, files: list[Path]) -> None:
    if path.is_dir():
        for entry in sorted(path.iterdir(), key=lambda p: p.name.encode()):
            _collect(entry, files)
    elif path.is_file():
        files.append(path)


def source_digest(root: Path = ROOT) -> str:
    files: list[Path] = []
    for name in BUILD_INPUTS:
        _collect(root / name, files)
    digest = hashlib.sha256()
    for path in files:
        relative = path.relative_to(root).as_posix().encode()
        data = path.read_bytes().replace(b"\r\n", b"\n")
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


def engine_build(target: str, profile: str = "release", root: Path = ROOT) -> str:
    with (root / "crates" / "medverify-daemon" / "Cargo.toml").open("rb") as stream:
        manifest = tomllib.load(stream)
    version = manifest["package"]["version"]
    if isinstance(version, dict):
        with (root / "Cargo.toml").open("rb") as stream:
            version = tomllib.load(stream)["workspace"]["package"]["version"]
    return f"medverify-daemon {version} {target} {profile} src-sha256:{source_digest(root)}"


def pins(*, quarter: str, target: str, profile: str = "release", level: str = "L2",
         checks: tuple[str, ...] = DOMAINS, layer1: Path = LAYER1) -> dict[str, Any]:
    return {
        "index_digest": index_digest(quarter, layer1),
        "policy_digest": policy_digest(),
        "engine_build": engine_build(target, profile),
        "quarter": quarter,
        "diagnostic_level": level,
        "checks": sorted(checks),
    }


def write_pins(path: Path, values: dict[str, Any]) -> None:
    path.write_text(json.dumps(values, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
