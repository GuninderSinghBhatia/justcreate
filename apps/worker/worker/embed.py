"""CLIP image and text embeddings (open_clip). Both live in one 512-d space, L2-normalised.

Without open_clip + torch (the desktop installer leaves them out: ~1 GB), or with EMBEDDINGS=off,
get_clip() gives NoClip: no vectors, and clustering compares tags and captions alone.

CLIP_MODEL / CLIP_PRETRAINED pick any open_clip model: ViT-B-32 / laion2b_s34b_b79k (default, low RAM),
ViT-B-16-SigLIP2 / webli or ViT-L-14 / laion2b_s32b_b82k (better at style; 768-d). Stored vectors
carry the model's `version`; clustering only compares vectors of the current version and embeds
the rest again (jobs.Worker._refresh).

STRUCTURE_MODEL (off by default): a DINOv2 model from timm, e.g. vit_small_patch14_dinov2.lvd142m.
Its embedding captures layout, density and composition rather than content (COLOR_FONT_TOOLS.md §12.3).
"""

from __future__ import annotations

import logging
import threading

import numpy as np
from PIL import Image

from .config import Settings

log = logging.getLogger(__name__)
_lock = threading.Lock()
_model = None
_structure: dict[str, Structure | None] = {}


class NoClip:
    """Stands in for CLIP when it isn't installed or is turned off: every vector is None."""

    version = "none"

    def image(self, image: Image.Image) -> None:
        return None

    def text(self, text: str) -> None:
        return None


class Clip:
    def __init__(self, settings: Settings):
        import open_clip  # heavy import: only when the worker actually embeds
        import torch

        self._torch = torch
        self.version = f"{settings.clip_model}/{settings.clip_pretrained}"
        self.model, _, self.preprocess = open_clip.create_model_and_transforms(
            settings.clip_model, pretrained=settings.clip_pretrained
        )
        self.model.eval()
        self.tokenizer = open_clip.get_tokenizer(settings.clip_model)

    def image(self, image: Image.Image) -> np.ndarray:
        with self._torch.no_grad():
            tensor = self.preprocess(image.convert("RGB")).unsqueeze(0)
            vec = self.model.encode_image(tensor)[0].float().numpy()
        return _normalise(vec)

    def text(self, text: str) -> np.ndarray:
        with self._torch.no_grad():
            tokens = self.tokenizer([text[:300]])
            vec = self.model.encode_text(tokens)[0].float().numpy()
        return _normalise(vec)


def get_clip(settings: Settings) -> Clip | NoClip:
    """Loads the model once per process (it takes a few seconds and ~600 MB of RAM)."""
    global _model
    with _lock:
        if getattr(settings, "embeddings", "auto") == "off":
            return NoClip()
        if _model is None:
            try:
                _model = Clip(settings)
            except ImportError as err:
                log.info("CLIP isn't installed (%s): clustering uses tags and captions only", err.name)
                _model = NoClip()
        return _model


class Structure:
    """DINOv2 image embedding (timm, which open_clip already brings): the CLS token, L2-normalised."""

    def __init__(self, name: str):
        import timm
        import torch

        self._torch = torch
        self.version = f"timm:{name}"
        self.model = timm.create_model(name, pretrained=True, num_classes=0)
        self.model.eval()
        config = timm.data.resolve_data_config({}, model=self.model)
        self.preprocess = timm.data.create_transform(**config)

    def image(self, image: Image.Image) -> np.ndarray:
        with self._torch.no_grad():
            tensor = self.preprocess(image.convert("RGB")).unsqueeze(0)
            vec = self.model(tensor)[0].float().numpy()
        return _normalise(vec)


def get_structure(settings: Settings) -> Structure | None:
    """The structure embedder when STRUCTURE_MODEL is set and timm + torch are installed, else None."""
    name = getattr(settings, "structure_model", None)
    if not name or getattr(settings, "embeddings", "auto") == "off":
        return None
    with _lock:
        if name not in _structure:
            try:
                _structure[name] = Structure(name)
            except ImportError as err:
                log.info("timm isn't installed (%s): no structure embeddings", err.name)
                _structure[name] = None
            except Exception as err:  # noqa: BLE001 - unknown model name, download failed: cluster without it
                log.warning("structure model %s not loaded: %s", name, str(err)[:200])
                _structure[name] = None
        return _structure[name]


def _normalise(vec: np.ndarray) -> np.ndarray:
    norm = np.linalg.norm(vec)
    return vec / norm if norm else vec
