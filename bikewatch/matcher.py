"""Score a listing against the stolen bike.

Two signals:

* Text: brand, model, distinctive components (the ZEB fork, Vivid coil
  shock and wheels survive a repaint), size, colour, and generic MTB words.
* Image: CLIP embeddings of the listing photos compared with your reference
  photos. CLIP captures frame shape, suspension layout and components as
  well as colour, so a resprayed frame can still score well. There is also a
  perceptual-hash check that flags a near-identical photo outright, which
  catches a thief reusing your own photos (from Strava, an old ad, etc.).

Raw CLIP similarity between any two mountain-bike photos is high (often
0.75+), so the image score is calibrated against the other bikes seen in
the same run: we care how much closer a listing is to *your* bike than an
ordinary bike is.
"""

from __future__ import annotations

import io
import logging
import re
import statistics
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from PIL import Image

log = logging.getLogger(__name__)

GENERIC_MTB = [
    "mtb", "mountain bike", "full suspension", "full sus", "dual suspension",
    "enduro", "trail bike", "29er", "27.5", "650b", "dropper", "coil",
]
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".heic"}


def _has(text: str, term: str) -> bool:
    return re.search(rf"(?<![a-z0-9]){re.escape(term.lower())}(?![a-z0-9])", text) is not None


@dataclass
class TextResult:
    score: float
    hits: list[str] = field(default_factory=list)


def text_score(text: str, bike: dict) -> TextResult:
    t = text.lower()
    hits, s = [], 0.0
    brand = (bike.get("brand") or "").lower()
    model = (bike.get("model") or "").lower()
    if brand and _has(t, brand):
        s += 0.45
        hits.append(brand)
    if model and _has(t, model):
        # "sight" is also an ordinary word; count it fully only next to the brand
        full = brand and re.search(rf"{re.escape(brand)}\W{{0,3}}{re.escape(model)}", t)
        s += 0.35 if full or not brand else 0.1
        hits.append(model)
    dist = [d for d in bike.get("distinctive_terms") or [] if _has(t, d)]
    if dist:
        s += min(0.6, 0.2 * len(dist))
        hits += dist
    size = bike.get("frame_size")
    if size and re.search(rf"\b(size\s*{size}|{size}\s*frame|medium)\b", t, re.I):
        s += 0.05
        hits.append(f"size {size}")
    colour = (bike.get("original_colour") or "").lower()
    if colour and (_has(t, colour) or any(_has(t, w) for w in colour.split() if len(w) > 3)):
        s += 0.05
        hits.append(colour)
    gen = [g for g in GENERIC_MTB if _has(t, g)]
    if gen:
        s += min(0.15, 0.05 * len(gen))
        hits += gen
    return TextResult(min(1.0, s), hits)


def excluded(text: str, bike: dict) -> str | None:
    t = text.lower()
    for term in bike.get("exclude_terms") or []:
        if _has(t, term):
            return term
    return None


def price_ok(price: float | None, bike: dict, band: dict) -> bool:
    if price is None or price == 0:
        return True  # "price on request" / swaps: keep
    value = bike.get("value_eur") or 0
    if not value:
        return True
    return band.get("min_fraction", 0) * value <= price <= band.get("max_fraction", 10) * value


# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------


def load_image(data: bytes) -> Image.Image | None:
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
        return img.convert("RGB")
    except Exception as e:  # noqa: BLE001 - any decode error just skips the image
        log.debug("bad image: %s", e)
        return None


def _augment(img: Image.Image) -> list[Image.Image]:
    """Reference views: original, mirror (non-drive side), and a centre crop."""
    w, h = img.size
    crop = img.crop((int(w * 0.1), int(h * 0.1), int(w * 0.9), int(h * 0.9)))
    return [img, img.transpose(Image.FLIP_LEFT_RIGHT), crop]


class Embedder:
    """CLIP image embeddings via fastembed (ONNX, no PyTorch, CPU friendly)."""

    def __init__(self, model_name: str = "Qdrant/clip-ViT-B-32-vision", cache_dir: str | None = None):
        from fastembed import ImageEmbedding

        self.model = ImageEmbedding(model_name, cache_dir=cache_dir)

    def embed(self, images: list[Image.Image]) -> np.ndarray:
        if not images:
            return np.zeros((0, 1), dtype=np.float32)
        vecs = np.array(list(self.model.embed(images)), dtype=np.float32)
        return vecs / np.linalg.norm(vecs, axis=1, keepdims=True)


class ImageMatcher:
    def __init__(self, embedder, reference_dir: Path):
        import imagehash

        self._imagehash = imagehash
        self.embedder = embedder
        refs = [
            img
            for p in sorted(reference_dir.iterdir())
            if p.suffix.lower() in IMAGE_EXTS
            and (img := load_image(p.read_bytes())) is not None
        ]
        if not refs:
            raise ValueError(f"no reference photos found in {reference_dir}")
        self.ref_hashes = [imagehash.phash(r) for r in refs]
        views = [v for r in refs for v in _augment(r)]
        self.ref_vecs = embedder.embed(views)
        log.info("loaded %d reference photos (%d views)", len(refs), len(views))

    def similarity(self, images: list[Image.Image]) -> tuple[float, bool]:
        """Best cosine similarity to any reference view, and whether any photo
        is a near-duplicate of a reference photo."""
        if not images:
            return 0.0, False
        dup = any(
            (self._imagehash.phash(img) - h) <= 8 for img in images for h in self.ref_hashes
        )
        vecs = self.embedder.embed(images)
        sims = vecs @ self.ref_vecs.T
        return float(sims.max()), dup


def calibrate(raw: float, baseline: float, ceiling: float = 0.97) -> float:
    """Map raw cosine similarity to 0..1, where 0 is 'an ordinary bike'
    (the run's baseline) and 1 is 'practically the same photo'."""
    if ceiling <= baseline:
        return 0.0
    return float(min(1.0, max(0.0, (raw - baseline) / (ceiling - baseline))))


def baseline_from(raws: list[float], default: float = 0.78) -> float:
    """Typical similarity of an unrelated bike: median of this run's listings,
    or a sensible default when there are too few to judge."""
    vals = [r for r in raws if r > 0]
    if len(vals) < 15:
        return default
    return statistics.median(vals)


def combine(text: float, image: float | None, weights: dict, dup: bool = False) -> float:
    if dup:
        return 1.0
    if image is None:
        return text
    wi, wt = weights.get("image", 0.65), weights.get("text", 0.35)
    # Whichever signal is strong should be able to carry the alert on its own:
    # a listing saying "Norco Sight ZEB Vivid" is a hit even with a bad photo,
    # and a perfect photo match is a hit even if titled just "bike".
    blended = wi * image + wt * text
    return float(min(1.0, max(blended, 0.9 * text, 0.9 * image)))
