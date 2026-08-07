"""Synthetic photon telemetry is deterministic and discriminator-consistent."""

from tisl.simulation import PHOTON_COUNT_THRESHOLD, synthetic_photon_histograms


def test_photon_histograms_are_deterministic_and_preserve_binary_marginals():
    marginals = ((17, 23), (31, 9))
    first = synthetic_photon_histograms(marginals, seed=42, point_index=3)
    second = synthetic_photon_histograms(marginals, seed=42, point_index=3)

    assert first == second
    assert len(first) == 2
    for histogram, (dark, bright) in zip(first, marginals, strict=True):
        assert sum(histogram) == dark + bright
        assert sum(histogram[:PHOTON_COUNT_THRESHOLD]) == dark
        assert sum(histogram[PHOTON_COUNT_THRESHOLD:]) == bright


def test_photon_random_stream_is_local_to_point_and_qubit():
    marginal = ((10, 10),)
    baseline = synthetic_photon_histograms(marginal, seed=7, point_index=0)
    assert baseline != synthetic_photon_histograms(marginal, seed=8, point_index=0)
    assert baseline != synthetic_photon_histograms(marginal, seed=7, point_index=1)
