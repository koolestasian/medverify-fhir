"""Pinned local model weights for the knowledge base and the Layer 2 auditor.

Each model is fixed to one Hugging Face commit, and every file to its size and SHA-256 in
eval/models.json. `fetch` downloads missing files into the ignored cache and refuses any byte
that differs from the pin; `local_dir` returns a verified directory without network access.
Model code never runs from the download: weights load from safetensors only.
"""

from __future__ import annotations

import hashlib
import json
import os
import urllib.request
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PINS = Path(__file__).with_name("models.json")
DEFAULT_CACHE = ROOT / ".cache" / "eval" / "models"
CHUNK = 1 << 20


class ModelError(RuntimeError):
    """A pinned model is missing, altered or cannot be fetched."""


@dataclass(frozen=True)
class FilePin:
    name: str
    size: int
    sha256: str


@dataclass(frozen=True)
class ModelPin:
    key: str
    repo: str
    revision: str
    license: str
    files: tuple[FilePin, ...]


def load_pins(path: Path = PINS) -> dict[str, ModelPin]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    pins = {}
    for key, entry in raw["models"].items():
        files = tuple(FilePin(name, spec["size"], spec["sha256"]) for name, spec in sorted(entry["files"].items()))
        pins[key] = ModelPin(key, entry["repo"], entry["revision"], entry["license"], files)
    return pins


def cache_root() -> Path:
    configured = os.environ.get("MEDVERIFY_MODEL_CACHE")
    return Path(configured) if configured else DEFAULT_CACHE


def model_dir(pin: ModelPin, root: Path | None = None) -> Path:
    return (root or cache_root()) / pin.repo.replace("/", "--") / pin.revision


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(CHUNK):
            digest.update(block)
    return digest.hexdigest()


def _matches(path: Path, pin: FilePin) -> bool:
    return path.is_file() and not path.is_symlink() and path.stat().st_size == pin.size and _digest(path) == pin.sha256


def _download(pin: ModelPin, file: FilePin, destination: Path) -> None:
    url = f"https://huggingface.co/{pin.repo}/resolve/{pin.revision}/{file.name}"
    partial = destination.with_name(destination.name + ".partial")
    digest = hashlib.sha256()
    size = 0
    request = urllib.request.Request(url, headers={"User-Agent": "medverify-eval/0.3"})
    with urllib.request.urlopen(request, timeout=120) as response, partial.open("wb") as out:
        while block := response.read(CHUNK):
            size += len(block)
            if size > file.size:
                break
            digest.update(block)
            out.write(block)
    if size != file.size or digest.hexdigest() != file.sha256:
        partial.unlink(missing_ok=True)
        raise ModelError(f"{pin.repo}@{pin.revision[:12]} {file.name} differs from its pin")
    os.replace(partial, destination)


def fetch(pin: ModelPin, root: Path | None = None) -> Path:
    """Download whatever is missing and verify every pinned file."""
    directory = model_dir(pin, root)
    for file in pin.files:
        path = directory / file.name
        if _matches(path, file):
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        _download(pin, file, path)
    return local_dir(pin, root)


def local_dir(pin: ModelPin, root: Path | None = None) -> Path:
    """The verified local copy of a model; never touches the network."""
    directory = model_dir(pin, root)
    for file in pin.files:
        if not _matches(directory / file.name, file):
            raise ModelError(
                f"{pin.repo}@{pin.revision[:12]} {file.name} is missing or altered; "
                "run: uv run --locked python scripts/prepare_eval.py auditor"
            )
    return directory
