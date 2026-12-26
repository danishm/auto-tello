"""From one camera picture to "how far can I fly straight ahead", in metres.

The depth model gives inverse depth up to an unknown scale and offset. The floor supplies both:
the drone knows its height, and the camera geometry says how far away the floor is at every
pixel. Fitting the model's output to that turns the whole picture into metres.

It therefore needs to see some floor. When it can't, the answer is "don't know", never a guess.
"""

from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np

# Measured from this drone turning on the spot (December 2026): two turns agreed within 6 %
# and 0.6 degrees.
FOCAL_PX = 945.0  # for a picture 960 wide
TILT_DEG = 12.0  # the camera looks slightly down

SIZE = (336, 252)  # model input; about 150 ms on this laptop's processor
HALF_WIDTH_M = 0.28  # the space the drone needs around its flight path
HALF_HEIGHT_M = 0.25
MAX_RANGE_M = 6.0
MIN_FLOOR_SHARE = 0.20  # of the lower picture; below this the fits were wrong in real footage
MIN_SCALE = 3.0
MIN_PIXELS = 60

_MEAN = np.array([0.485, 0.456, 0.406], np.float32)
_STD = np.array([0.229, 0.224, 0.225], np.float32)


@dataclass(frozen=True)
class Measurement:
    ahead: float | None  # metres of free path, up to MAX_RANGE_M; None = can't tell
    floor: float  # how much of the lower picture was recognised as floor


def model_input(picture: np.ndarray) -> np.ndarray:
    """SIZE-sized BGR picture to the model's input tensor."""
    rgb = cv2.cvtColor(picture, cv2.COLOR_BGR2RGB).astype(np.float32) / 255
    return ((rgb - _MEAN) / _STD).transpose(2, 0, 1)[None]


def _rays(shape: tuple[int, int]) -> tuple[np.ndarray, np.ndarray]:
    height, width = shape
    focal = FOCAL_PX * width / 960
    u, v = np.meshgrid(np.arange(width) + 0.5 - width / 2, np.arange(height) + 0.5 - height / 2)
    return u / focal, v / focal


def _fit_floor(inverse: np.ndarray, value: np.ndarray, seed: int) -> tuple[float, float, float] | None:
    """(scale, offset, share) of value = scale * inverse + offset, ignoring furniture."""
    rng = np.random.default_rng(seed)
    first, second = rng.integers(0, len(inverse), (2, 300))
    apart = np.abs(inverse[first] - inverse[second]) > 0.12
    first, second = first[apart], second[apart]
    if not len(first):
        return None
    scale = (value[first] - value[second]) / (inverse[first] - inverse[second])
    offset = value[first] - scale * inverse[first]
    plausible = (scale > MIN_SCALE) & (np.abs(offset) < 4)
    scale, offset = scale[plausible], offset[plausible]
    if not len(scale):
        return None
    tolerance = 0.035 * float(value.max())
    inside = np.abs(value[None] - scale[:, None] * inverse[None] - offset[:, None]) < tolerance
    chosen = inside[inside.sum(axis=1).argmax()]
    if chosen.sum() < 20:
        return None
    a, b = np.polyfit(inverse[chosen], value[chosen], 1)
    return float(a), float(b), float(chosen.mean())


def measure(
    model_output: np.ndarray, height_m: float, pitch_deg: float, seed: int = 0
) -> tuple[Measurement, np.ndarray | None]:
    """The free path ahead, and the distance picture in metres (None if unknown)."""
    if height_m < 0.3:
        return Measurement(None, 0.0), None
    x, y = _rays(model_output.shape)
    tilt = np.radians(TILT_DEG - pitch_deg)
    drop = y * np.cos(tilt) + np.sin(tilt)  # how far a ray sinks per metre of depth
    lower = np.zeros(model_output.shape, bool)
    lower[int(model_output.shape[0] * 0.55) :: 3, ::5] = True
    fit = _fit_floor(drop[lower] / height_m, model_output[lower], seed)
    if not fit:
        return Measurement(None, 0.0), None
    scale, offset, share = fit
    if share < MIN_FLOOR_SHARE or scale < MIN_SCALE:
        return Measurement(None, share), None
    depth = 1 / np.clip((model_output - offset) / scale, 1e-3, None)
    ahead = depth * (np.cos(tilt) - y * np.sin(tilt))
    in_path = (np.abs(x * depth) < HALF_WIDTH_M) & (np.abs(drop * depth) < HALF_HEIGHT_M)
    in_path &= ahead < MAX_RANGE_M
    free = MAX_RANGE_M
    if in_path.sum() >= MIN_PIXELS:
        free = float(np.percentile(ahead[in_path], 5))
    return Measurement(free, share), ahead
