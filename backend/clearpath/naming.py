"""Naming what's on the route: "laundry basket" rather than "something".

It runs in the worker, in numpy, like the detection. No picture is sent anywhere. The network
is small (a Vision Transformer that Google trained on public pictures; see
scripts/build_object_names.py) and doesn't change: nothing here is trained on anyone's home.

It looks only at the marked spot, and gives two things:

  name   one of things.THINGS, or None when it isn't sure. On public photos at the size things
         have on a hallway floor, it named about half, and 93% of those names were right.
  look   192 numbers that sum up what the spot looks like, so a later picture of the same thing
         can be recognised (learning.py). It isn't a picture and can't be turned back into one
         in any useful way.

It isn't meant for people or pets. When the spot looks like one, there is no name and no look.
That isn't perfect: on 320 public photos of people and pets, 11 got the name of a thing, mostly
the shoes someone wore. It can't tell who someone is.
"""

from __future__ import annotations

import base64
import io
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import numpy as np
from PIL import Image

NETWORK = Path(__file__).parent / "object_names.npz"
SIZE, PATCH, LAYERS, HEAD = 224, 16, 12, 64
AROUND = 1.15  # how much of the picture to take, compared with the longer side of the spot
# How sure it has to be: the share of all 21,843 classes that says so, and how far ahead of the next name.
MIN_SHARE, MIN_LEAD = 0.12, 1.5


@dataclass(frozen=True)
class Look:
    name: str | None
    vector: str  # packed; "" when it looks like a person or a pet


class ObjectNamer:
    def __init__(self) -> None:
        with np.load(NETWORK, allow_pickle=False) as saved:
            self.names = [str(n) for n in saved["names"]]
            self.groups = saved["groups"]
            self.w = {
                k: saved[k].astype(np.float32) * (saved[k + "_scale"] if k + "_scale" in saved.files else 1)
                for k in saved.files
                if k not in ("names", "groups") and not k.endswith("_scale")
            }

    def look(self, content: bytes, box: list[float]) -> Look:
        """`box` is left, top, right, bottom as shares of the picture, as in WatchedThing."""
        features = self._features(_crop(content, box))
        scores = features @ self.w["head/kernel"] + self.w["head/bias"]
        shares = np.exp(scores - scores.max())
        shares /= shares.sum()
        named = self.groups >= 0
        by_name = np.bincount(self.groups[named], shares[named], minlength=len(self.names) + 1)
        best, second = np.argsort(by_name)[::-1][:2]
        if best == len(self.names) and by_name[best] >= MIN_SHARE:  # people and pets
            return Look(None, "")
        sure = best < len(self.names) and by_name[best] >= max(MIN_SHARE, MIN_LEAD * by_name[second])
        return Look(self.names[best] if sure else None, _pack(features))

    # The network itself: https://arxiv.org/abs/2010.11929, figure 1.

    def _dense(self, x: np.ndarray, name: str) -> np.ndarray:
        return x @ self.w[name + "/kernel"] + self.w[name + "/bias"]

    def _norm(self, x: np.ndarray, name: str) -> np.ndarray:
        spread = np.sqrt(x.var(axis=-1, keepdims=True) + 1e-6)
        return (x - x.mean(axis=-1, keepdims=True)) / spread * self.w[name + "/scale"] + self.w[name + "/bias"]

    def _features(self, pixels: np.ndarray) -> np.ndarray:
        n = SIZE // PATCH
        x = pixels.astype(np.float32) / 127.5 - 1
        x = x.reshape(n, PATCH, n, PATCH, 3).transpose(0, 2, 1, 3, 4).reshape(n * n, -1)
        x = np.vstack([self.w["cls"], self._dense(x, "embedding")]) + self.w["posembed_input/pos_embedding"]
        for i in range(LAYERS):
            layer = f"encoderblock_{i}/"
            y = self._norm(x, layer + "LayerNorm_0")
            q, k, v = (
                self._dense(y, layer + part).reshape(len(x), -1, HEAD).transpose(1, 0, 2)
                for part in ("query", "key", "value")
            )
            attention = q @ k.transpose(0, 2, 1) / HEAD**0.5
            attention = np.exp(attention - attention.max(axis=-1, keepdims=True))
            attention /= attention.sum(axis=-1, keepdims=True)
            x = x + self._dense((attention @ v).transpose(1, 0, 2).reshape(x.shape), layer + "out")
            y = self._dense(self._norm(x, layer + "LayerNorm_2"), layer + "Dense_0")
            y = 0.5 * y * (1 + np.tanh(np.sqrt(2 / np.pi) * (y + 0.044715 * y**3)))  # GELU
            x = x + self._dense(y, layer + "Dense_1")
        return self._norm(x[0], "encoder_norm")


@lru_cache(maxsize=1)
def object_namer() -> ObjectNamer:
    """Loaded when the first obstruction is found, and kept."""
    return ObjectNamer()


def _crop(content: bytes, box: list[float]) -> np.ndarray:
    image = Image.open(io.BytesIO(content), formats=["JPEG"]).convert("RGB")
    left, right = box[0] * image.width, box[2] * image.width
    top, bottom = box[1] * image.height, box[3] * image.height
    side = min(max(right - left, bottom - top, 16) * AROUND, *image.size)
    x = min(max((left + right - side) / 2, 0), image.width - side)
    y = min(max((top + bottom - side) / 2, 0), image.height - side)
    return np.asarray(image.resize((SIZE, SIZE), Image.Resampling.BICUBIC, box=(x, y, x + side, y + side)))


def _pack(features: np.ndarray) -> str:
    """As whole numbers from -127 to 127: only the direction matters."""
    return base64.b64encode(np.round(features / np.abs(features).max() * 127).astype(np.int8).tobytes()).decode()
