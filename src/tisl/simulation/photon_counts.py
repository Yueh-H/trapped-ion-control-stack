"""Deterministic synthetic photon-count readout for software-only lanes.

The binary outcome model and the photon-count model are intentionally separate.
Adapters must opt in to this module and publish the resulting histogram through
the typed :class:`tisl.contracts.LivePoint` field; presentation code must never
reinterpret a ``0/1`` outcome histogram as photon telemetry.

This model is synthetic.  It is useful for exercising discriminator, transport,
and GUI code, but it is not a model fitted to a PMT, camera, or physical ion.
"""

from __future__ import annotations

import math
import random

DARK_MEAN_COUNT = 2.0
BRIGHT_MEAN_COUNT = 12.0
PHOTON_COUNT_THRESHOLD = 6

_STREAM_MASK = (1 << 64) - 1
_STREAM_SALT = 0x9E3779B97F4A7C15


def synthetic_photon_histograms(
    marginals: tuple[tuple[int, int], ...],
    *,
    seed: int,
    point_index: int,
) -> tuple[tuple[int, ...], ...]:
    """Return one per-qubit photon histogram consistent with binary marginals.

    A dark outcome is sampled from the dark Poisson distribution conditioned to
    remain below :data:`PHOTON_COUNT_THRESHOLD`; a bright outcome is conditioned
    to remain at or above it.  Therefore applying the declared discriminator to
    the histogram exactly recovers the adapter's existing dark/bright counts.

    Photon sampling uses a point-local random stream.  Adding this presentation
    telemetry consequently cannot perturb the adapter's primary outcome stream.
    """

    histograms: list[tuple[int, ...]] = []
    for position, (dark, bright) in enumerate(marginals):
        if dark < 0 or bright < 0:
            raise ValueError("marginal counts must be non-negative")
        rng = random.Random(_stream_seed(seed, point_index, position))
        bins = [0] * (PHOTON_COUNT_THRESHOLD + 1)
        for _ in range(dark):
            _increment(bins, _conditioned_poisson(
                rng, DARK_MEAN_COUNT, bright=False,
            ))
        for _ in range(bright):
            _increment(bins, _conditioned_poisson(
                rng, BRIGHT_MEAN_COUNT, bright=True,
            ))
        histograms.append(tuple(bins))
    return tuple(histograms)


def _stream_seed(seed: int, point_index: int, qubit_position: int) -> int:
    if point_index < 0 or qubit_position < 0:
        raise ValueError("point and qubit positions must be non-negative")
    mixed = int(seed) & _STREAM_MASK
    mixed ^= (_STREAM_SALT * (point_index + 1)) & _STREAM_MASK
    mixed ^= ((_STREAM_SALT >> 1) * (qubit_position + 1)) & _STREAM_MASK
    return mixed


def _increment(bins: list[int], photon_count: int) -> None:
    if photon_count >= len(bins):
        bins.extend([0] * (photon_count + 1 - len(bins)))
    bins[photon_count] += 1


def _conditioned_poisson(
    rng: random.Random,
    mean: float,
    *,
    bright: bool,
) -> int:
    # The chosen means put almost all mass on the requested side, so this is
    # normally one draw.  The explicit bound keeps the simulator fail-closed if
    # constants are changed incompatibly later.
    for _attempt in range(10_000):
        count = _poisson(rng, mean)
        if (count >= PHOTON_COUNT_THRESHOLD) is bright:
            return count
    raise RuntimeError("synthetic photon discriminator could not produce a conditioned sample")


def _poisson(rng: random.Random, mean: float) -> int:
    if mean <= 0.0:
        raise ValueError("Poisson mean must be positive")
    limit = math.exp(-mean)
    product = 1.0
    count = 0
    while product > limit:
        count += 1
        product *= rng.random()
    return count - 1


__all__ = [
    "BRIGHT_MEAN_COUNT",
    "DARK_MEAN_COUNT",
    "PHOTON_COUNT_THRESHOLD",
    "synthetic_photon_histograms",
]
