"""Dense passage embeddings from the pinned sentence encoder, computed on the CPU."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import torch
from numpy.typing import NDArray
from transformers import AutoModel, AutoTokenizer

from eval.models import load_pins, local_dir

MAX_TOKENS = 256


class Embedder:
    """Mean-pooled, L2-normalised sentence embeddings (all-MiniLM-L6-v2 at its pinned commit)."""

    def __init__(self, directory: Path | None = None) -> None:
        pin = load_pins()["embedding"]
        self.revision = pin.revision
        path = directory or local_dir(pin)
        torch.use_deterministic_algorithms(True)
        self.tokenizer = AutoTokenizer.from_pretrained(path, local_files_only=True)  # type: ignore[no-untyped-call]
        self.model = AutoModel.from_pretrained(path, local_files_only=True, use_safetensors=True)
        self.model.eval()

    def encode(self, texts: list[str]) -> NDArray[np.float32]:
        if not texts:
            return np.zeros((0, self.model.config.hidden_size), dtype=np.float32)
        batch = self.tokenizer(texts, padding=True, truncation=True, max_length=MAX_TOKENS, return_tensors="pt")
        with torch.inference_mode():
            hidden = self.model(**batch).last_hidden_state
        mask = batch["attention_mask"].unsqueeze(-1).to(hidden.dtype)
        pooled = (hidden * mask).sum(dim=1) / mask.sum(dim=1).clamp(min=1e-9)
        normalised = torch.nn.functional.normalize(pooled, p=2, dim=1)
        return np.ascontiguousarray(normalised.numpy(), dtype=np.float32)
