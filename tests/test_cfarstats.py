"""What the windows and the padding do to the CA-CFAR's false-alarm rate (ROADMAP P2 #0).

Acceptance: the cell correlation is the spectrum of w^2; independent cells
give the textbook Pfa exactly; the exact per-cell Pfa matches a Monte Carlo
of the CFAR itself on windowed, padded noise maps -- including where the
first-order form fails -- and the time engine's noise-only frame.
"""

import math

import numpy as np
import pytest
from conftest import SUBARRAY

from fmcw_radar.config import RadarConfig, apply_overrides
from fmcw_radar.engine import run_statistical, run_time
from fmcw_radar.processing.cfar import ca_cfar_2d, cfar_window, threshold_factor
from fmcw_radar.processing.cfarstats import (cell_correlation, cfar_form_2d, cfar_pd, cfar_snr_for_pd, cfar_statistics, cfar_statistics_2d,
                                             correlation_length, count_clusters, noise_map, tone_response, training_mask)
from fmcw_radar.processing.detection import cfar_pd_monte_carlo, pd_swerling0, snr_for_pd
from fmcw_radar.processing.windows import window


def _measure(wd, pad_d, wr, pad_r, guard, train, pfa, frames, seed=0, n_looks=1):
    rng = np.random.default_rng(seed)
    hits = cells = clusters = 0
    for _ in range(frames):
        pm = noise_map(wd, pad_d, wr, pad_r, rng, n_looks)
        _, det = ca_cfar_2d(pm, guard, train, pfa, n_looks)
        hits += int(det.sum())
        clusters += count_clusters(det)
        cells += pm.size
    return hits / cells, clusters


def test_cell_correlation_is_the_spectrum_of_the_squared_window():
    n = 64
    assert np.allclose(cell_correlation(window("rect", n), 1, [0, 1, 2, 5]), [1, 0, 0, 0], atol=1e-12)
    # Hann^2 = 3/8 - cos / 2 + cos2 / 8: its spectrum has lines at 0, +-1, +-2 only
    r = cell_correlation(window("hann", n), 1, [0, 1, 2, 3])
    assert np.allclose(r, [1.0, -2.0 / 3.0, 1.0 / 6.0, 0.0], atol=1e-12)
    # zero-padding interpolates: a quarter of a bin away the cells are nearly the same sample
    assert abs(cell_correlation(window("hann", n), 4, [1])[0]) > 0.95
    assert correlation_length(window("rect", n), 1) == pytest.approx(1.0)
    assert correlation_length(window("hann", n), 1) == pytest.approx(35.0 / 18.0, rel=1e-9)        # N sum w^4 / (sum w^2)^2
    assert correlation_length(window("hann", n), 4) == pytest.approx(4 * 35.0 / 18.0, rel=1e-9)
    # the definition: the sum of |R|^2 over every padded lag
    assert np.sum(np.abs(cell_correlation(window("hann", n), 4, np.arange(4 * n))) ** 2) == pytest.approx(4 * 35.0 / 18.0, rel=1e-9)


def test_training_mask_counts_the_ring():
    m = training_mask(2, 8)
    assert m.shape == (21, 21) and int(m.sum()) == 21 * 21 - 5 * 5 and not m[10, 10] and not m[8, 12] and m[7, 10]


def test_independent_cells_give_the_textbook_pfa_exactly():
    for pfa in (1e-2, 1e-4, 1e-6):
        s = cfar_statistics_2d(window("rect", 64), 1, window("rect", 256), 1, 2, 8, pfa)
        assert s["n_train_eff"] == pytest.approx(416.0, rel=1e-9) and s["cut_correlation"] == pytest.approx(0.0, abs=1e-12)
        assert s["pfa_cell"] == pytest.approx(pfa, rel=1e-6)
        assert s["pfa_training_only"] == pytest.approx(pfa, rel=1e-9) and s["pfa_first_order"] == pytest.approx(pfa, rel=1e-6)
        assert (1.0 + threshold_factor(416, pfa) / 416) ** -416 == pytest.approx(pfa, rel=1e-9)


def test_default_map_two_effects_that_nearly_cancel():
    """Hann / Hann, range pad x4, guard 2 + train 8: the 416 training cells
    are worth 33 (alone: Pfa x2.7) and the half-bin guard leaves them
    correlated with the test cell (alone: Pfa x0.26); together 1.02e-4."""
    cfg = apply_overrides(RadarConfig(), {"chirp.n_chirps": 32})
    s = cfar_statistics(cfg)
    assert s["n_train"] == 416 and s["n_train_eff"] == pytest.approx(33.4, abs=0.2)
    assert s["guard_bins_range"] == 0.5 and s["cut_correlation"] == pytest.approx(0.0151, abs=0.0005)
    assert s["pfa_training_only"] > 2.5e-4 and s["pfa_cut_only"] < 0.3e-4
    assert s["pfa_cell"] == pytest.approx(1.02e-4, rel=0.02)
    assert s["cells_in_band"] == 32 * 1600 and s["independent_looks"] == pytest.approx(51200 / (4 * (35 / 18) ** 2), rel=1e-6)
    assert s["false_alarm_cells_per_frame"] == pytest.approx(51200 * s["pfa_cell"])
    wide = cfar_statistics(apply_overrides(cfg, {"processing.cfar_guard": 8}))               # two bins of guard
    assert wide["cut_correlation"] < 1e-3 and wide["pfa_cell"] == pytest.approx(wide["pfa_training_only"], rel=0.05) and wide["pfa_cell"] > 1.5e-4
    carried = run_statistical(cfg).cfar
    assert all(carried[k] == v for k, v in s.items())


@pytest.mark.parametrize("case", [
    ("hann", 32, 1, "hann", 500, 4, 2, 8, 1e-2, 40),            # the default processing
    ("hann", 32, 1, "hann", 500, 4, 2, 8, 1e-3, 80),
    ("hann", 32, 1, "hann", 500, 1, 2, 8, 1e-2, 80),            # no padding: only the window correlates
    ("rect", 32, 1, "rect", 500, 4, 2, 8, 1e-2, 40),            # padding alone
    ("hann", 32, 4, "hann", 500, 4, 2, 8, 1e-2, 20),            # the guard inside the main lobe on both axes
], ids=["default-1e-2", "default-1e-3", "hann-unpadded", "rect-padded", "padded-both"])
def test_exact_pfa_is_what_the_cfar_does_on_correlated_noise(case):
    wd_name, m, pad_d, wr_name, n, pad_r, guard, train, pfa, frames = case
    wd, wr = window(wd_name, m), window(wr_name, n)
    s = cfar_statistics_2d(wd, pad_d, wr, pad_r, guard, train, pfa)
    measured, clusters = _measure(wd, pad_d, wr, pad_r, guard, train, pfa, frames)
    assert clusters > 400                                                    # the count is clustered: this is the sample size
    assert measured == pytest.approx(s["pfa_cell"], rel=5.0 / math.sqrt(clusters) + 0.02)
    if pad_d == 4:
        # the first-order form is off by a third here (alpha c = 0.4); the exact one is not
        assert abs(s["pfa_first_order"] / s["pfa_cell"] - 1.0) > 0.3 and s["pfa_cell"] < 0.7 * pfa


def test_training_window_is_clipped_to_a_short_axis():
    """Eight chirps against a 21-cell window: unclipped it wraps the Doppler
    axis 2.6 times and takes the test cell itself in (the realised Pfa fell
    to 1.4e-6 for a design of 1e-4).  Clipped to 3 cells each side it stays
    within a factor of two of the design, and the closed form follows."""
    assert cfar_window((8, 4000), 2, 8) == ((3, 2), (10, 2))
    assert cfar_window((2, 4000), 2, 8) == ((0, 0), (10, 2)) and cfar_window((64, 4000), 2, 8) == ((10, 2), (10, 2))
    assert training_mask(2, 8, (8, 4000)).shape == (7, 21) and int(training_mask(2, 8, (8, 4000)).sum()) == 7 * 21 - 5 * 5
    assert np.array_equal(training_mask(2, 8, (64, 4000)), training_mask(2, 8))
    cfg = apply_overrides(RadarConfig(), {"chirp.n_chirps": 8})
    s = cfar_statistics(cfg)
    assert s["window_half_doppler"] == 3 and s["n_train"] == 122 and 0.5e-4 < s["pfa_cell"] < 1.0e-4
    s2 = cfar_statistics(apply_overrides(cfg, {"processing.cfar_pfa": 1e-2}))
    measured, clusters = _measure(window("hann", 8), 1, window("hann", 1000), 4, 2, 8, 1e-2, 40)
    assert measured == pytest.approx(s2["pfa_cell"], rel=5.0 / math.sqrt(clusters) + 0.02)
    # a map with no room for a single training cell is refused
    with pytest.raises(ValueError, match="no training cells"):
        ca_cfar_2d(np.ones((1, 3)), 2, 8, 1e-3)


def test_threshold_factor_for_a_sum_of_looks():
    """K looks summed: the test cell over itself plus the training sum is
    Beta(K, K N).  K = 1 is the exponential closed form bit for bit; K = 8
    asks 4.6 dB over the mean where the exponential factor asks 9.7 dB, and
    the exponential factor on the sum would give a Pfa of 1e-23."""
    assert threshold_factor(416, 1e-4, 1) == 416 * (1e-4 ** (-1 / 416) - 1)
    a8 = threshold_factor(416, 1e-4, 8)
    assert 10 * math.log10(a8) == pytest.approx(4.6, abs=0.05) and 10 * math.log10(threshold_factor(416, 1e-4)) == pytest.approx(9.7, abs=0.05)
    for k in (1, 2, 8, 16):
        for pfa in (1e-2, 1e-4, 1e-6):
            s = cfar_statistics_2d(window("rect", 64), 1, window("rect", 256), 1, 2, 8, pfa, k)
            assert s["pfa_cell"] == pytest.approx(pfa, rel=1e-5), (k, pfa)       # independent cells: the residue is the Beta tail
    s = cfar_statistics_2d(window("rect", 64), 1, window("rect", 256), 1, 2, 8, 1e-4, 8)
    assert s["pfa_with_single_look_factor"] < 1e-20 and s["single_look_factor_penalty_db"] == pytest.approx(5.1, abs=0.05)
    # correlated cells, 8 looks, against the CFAR itself
    wd, wr = window("hann", 32), window("hann", 500)
    s = cfar_statistics_2d(wd, 1, wr, 4, 2, 8, 1e-2, 8)
    measured, clusters = _measure(wd, 1, wr, 4, 2, 8, 1e-2, 12, n_looks=8)
    assert clusters > 400 and measured == pytest.approx(s["pfa_cell"], rel=5.0 / math.sqrt(clusters) + 0.02)


def _tone_pd(wd, wr, pad_r, guard, train, pfa, snr_db, frames, seed=0, per_frame=24):
    """Tones on the grid, far apart, in white noise: how often the CFAR flags their own cells."""
    m, n = wd.size, wr.size
    rng = np.random.default_rng(seed)
    amp = 10 ** (snr_db / 20) * math.sqrt((wd ** 2).sum() * (wr ** 2).sum()) / (wd.sum() * wr.sum())
    cols = (np.arange(per_frame) * (n // per_frame) + 7) % n
    rows = (np.arange(per_frame) * 5 + 3) % m
    hit = 0
    for _ in range(frames):
        x = (rng.standard_normal((m, n)) + 1j * rng.standard_normal((m, n))) / math.sqrt(2)
        for r, c in zip(rows, cols):
            x = x + amp * np.exp(2j * np.pi * (rng.uniform() + c * np.arange(n)[None, :] / n + r * np.arange(m)[:, None] / m))
        y = np.fft.fft(np.fft.fft(x * wr[None, :], n * pad_r, axis=1) * wd[:, None], axis=0)
        _, det = ca_cfar_2d(np.abs(y) ** 2, guard, train, pfa)
        hit += int(det[rows, cols * pad_r].sum())
    return hit / (frames * per_frame)


def independent_cells(n: int, pfa: float, looks: int = 1) -> dict:
    """What ``cfar_pd`` reads of ``n`` independent training cells with nothing of the target in them: the cell under
    test alone in the positive direction, ``n`` equal negative eigenvalues ``alpha / n``."""
    a = threshold_factor(n, pfa, looks)
    return {"n_looks": looks, "threshold_factor": a, "form_positive": 1.0,
            "form_threshold_k1": a, "form_threshold_k2": a * a / n, "form_threshold_k3": a ** 3 / n ** 2,
            "form_tone_cell": 1.0, "form_tone_k1": 0.0, "form_tone_k2": 0.0, "form_tone_k3": 0.0}


def test_cfar_pd_closed_form():
    """Independent cells: the 1-D Monte Carlo of milestone 2, and the known
    noise level as N grows.  On the default map: tones in noise through the
    CFAR itself; a Pd of 0.9 costs 0.28 dB more than the known noise
    level, part of it the target's own leak into its training cells."""
    snr = np.array([6.0, 10.0, 14.0])
    ind16 = independent_cells(16, 1e-4)
    # the hand-written numbers are the library's for such cells: a 5 x 5 window less its 3 x 3 guard, nothing windowed
    lib = cfar_statistics_2d(window("rect", 16), 1, window("rect", 64), 1, 1, 1, 1e-4)
    assert lib["n_train"] == 16 and lib["form_rank"] == 17
    assert all(lib[k] == pytest.approx(v, rel=1e-9, abs=1e-12) for k, v in ind16.items())
    assert np.allclose(cfar_pd(snr, ind16), cfar_pd_monte_carlo(snr, 1e-4, 16, 100_000, seed=4), atol=0.01)
    assert float(cfar_pd(-300.0, ind16)[0]) == pytest.approx(1e-4, rel=1e-6)      # the threshold is a Gamma there: nothing approximated
    assert np.allclose(cfar_pd(snr, independent_cells(4000, 1e-4)), pd_swerling0(snr, 1e-4), atol=0.005)
    wd, wr = window("hann", 32), window("hann", 1000)
    s = cfar_statistics_2d(wd, 1, wr, 4, 2, 8, 1e-4)
    assert s["tone_leak"] == pytest.approx(0.0062, abs=0.0005)
    assert float(cfar_pd(-300.0, s)[0]) == pytest.approx(s["pfa_cell"], rel=0.02)      # 0.9 % under: the three-moment threshold's far tail
    for snr_db in (9.0, 12.0):
        assert _tone_pd(wd, wr, 4, 2, 8, 1e-4, snr_db, 30) == pytest.approx(float(cfar_pd(snr_db, s)[0]), abs=0.025)
    loss = cfar_snr_for_pd(0.9, s) - snr_for_pd(0.9, 1e-4)
    assert 0.2 < loss < 0.4
    assert cfar_snr_for_pd(0.9, ind16) - snr_for_pd(0.9, 1e-4) == pytest.approx(1.35, abs=0.1)        # milestone 2's N = 16 loss


def _tone_field(wd, pad_d, wr, pad_r, guard, train):
    mask = training_mask(guard, train, (wd.size * pad_d, wr.size * pad_r))
    h0, h1 = mask.shape[0] // 2, mask.shape[1] // 2
    return np.concatenate([[1.0], (tone_response(wd, pad_d, np.arange(-h0, h0 + 1))[:, None]
                                   * tone_response(wr, pad_r, np.arange(-h1, h1 + 1))[None, :])[mask]])


@pytest.mark.parametrize("name, wd, pad_d, wr, pad_r, guard, train, looks, tol", [
    ("the default map's windows and padding", "hann", 1, "hann", 4, 2, 8, 1, 3e-5),
    ("Blackman", "blackman", 1, "blackman", 4, 2, 8, 1, 1e-4),
    ("eight looks", "hann", 1, "hann", 4, 2, 8, 8, 3e-5),
    ("nothing windowed", "rect", 1, "rect", 1, 2, 8, 1, 1e-7),
    ("four looks, a small window", "hann", 1, "hann", 1, 1, 2, 4, 3e-5),
    # padded on both axes, the guard is deep inside the main lobe on both (alpha c = 1.5): a few directions carry the
    # threshold and three moments describe it less well -- where the first-order form gave no figure at all (0)
    ("both axes padded, the guard inside the main lobe", "blackman", 4, "blackman", 4, 2, 8, 1, 3e-3)])
def test_pd_is_the_cfars_own_test_with_the_field_as_its_mean(name, wd, pad_d, wr, pad_r, guard, train, looks, tol):
    """``cfar_pd`` against the same probability with nothing approximated (the inversion of the form's
    characteristic function), across the curve."""
    w_d, w_r = window(wd, 32), window(wr, 256)
    st = cfar_statistics_2d(w_d, pad_d, w_r, pad_r, guard, train, 1e-4, looks)
    form = cfar_form_2d(w_d, pad_d, w_r, pad_r, guard, train, 1e-4, looks)
    field = _tone_field(w_d, pad_d, w_r, pad_r, guard, train)
    assert form.outside(field) < 1e-5 and form.rank == st["form_rank"] <= st["n_train"] + 1
    assert form.coords(field) == pytest.approx([st["form_tone_cell"], st["form_tone_k1"], st["form_tone_k2"], st["form_tone_k3"]], rel=1e-12)
    need = cfar_snr_for_pd(0.9, st)
    b2 = form.project(field)
    for snr_db in (need - 6.0, need - 3.0, need - 1.0, need, need + 2.0):
        assert float(cfar_pd(snr_db, st)[0]) == pytest.approx(form.pd_by_inversion(looks * 10.0 ** (snr_db / 10.0) * b2), abs=tol), (name, snr_db)
    # and with no field the inversion is the exact false-alarm probability (the residue formula's); the figure the
    # library quotes is under it there by what three moments miss of the threshold's far tail
    assert form.pd_by_inversion(0.0 * b2) == pytest.approx(st["pfa_cell"], rel=1e-5)
    low = float(cfar_pd(-300.0, st)[0]) / st["pfa_cell"]
    assert (0.2 < low < 0.3) if tol > 1e-3 else (0.97 < low <= 1.0 + 1e-9)
    # a padded map's cells hold fewer directions than there are cells; a field that is not this map's lies outside them
    if pad_r > 1:
        rng = np.random.default_rng(0)
        assert form.rank < 0.6 * field.size and form.outside(rng.standard_normal(field.size) + 1j * rng.standard_normal(field.size)) > 0.5
    else:
        assert form.rank == field.size


def test_a_target_every_node_sees_over_the_threshold_has_probability_exactly_one():
    """The quadrature's weights sum to 1 only to the last place.  0.2.44 divided them by their sum and added up: a
    quarter of the strong targets came out at 1 - 4e-16, which of them depending on the machine's rounding -- two
    runs of one config at SNRs 0.08 dB apart (the two chirp engines) then disagreed on a headline number on one CI
    runner and not on another.  The part over the threshold over the two parts' sum is 1 when the other part is 0."""
    for n_looks, pad in ((1, 4), (4, 1)):
        st = cfar_statistics_2d(window("hann", 32 // n_looks), 1, window("hann", 256), pad, 2, 8, 1e-4, n_looks=n_looks)
        need = cfar_snr_for_pd(0.9, st)
        assert np.all(cfar_pd(np.linspace(need + 14.0, need + 50.0, 4001), st) == 1.0)
        form = cfar_form_2d(window("hann", 32 // n_looks), 1, window("hann", 256), pad, 2, 8, 1e-4, n_looks=n_looks)
        strong = np.array([[1e4, 1.0, 1.0, 1.0], [3.3e5, 20.0, 5.0, 1.0], [1e9, 1e5, 1e4, 1e3]])
        assert np.all(form.pd(strong) == 1.0)
        weak = form.pd(np.array([[1e-3, 1e4, 1e3, 1e2]]))                       # a field on the training cells alone
        assert weak[0] == 0.0


def test_the_first_order_form_dropped_a_term_that_always_helps():
    """Until 0.2.44 the training mean was ``c_w S + c |n|^2 + (1 - c) G``: the target's leak and the noise added as
    powers.  The noise in a training cell that is correlated with the test cell's beats against the leak there, in
    step with the beat in the test cell: where the noise pulls the cell down it pulls the threshold down too.  The
    old form, written out here, is 0.02 under the form's own figure at Pd 0.9; with that one term put back it is
    within 0.003."""
    from scipy.special import roots_genlaguerre
    from fmcw_radar.processing.detection import ncx2_sf

    w_d, w_r = window("hann", 64), window("hann", 1000)                                 # the default map
    st = cfar_statistics_2d(w_d, 1, w_r, 4, 2, 8, 1e-4)
    a, c, c_w, n_eff = st["threshold_factor"], st["cut_correlation"], st["tone_leak"], st["n_train_eff"]
    mask = training_mask(2, 8, (64, 4000))
    h0, h1 = mask.shape[0] // 2, mask.shape[1] // 2
    leak = _tone_field(w_d, 1, w_r, 4, 2, 8)[1:]
    noise = (cell_correlation(w_d, 1, np.arange(-h0, h0 + 1))[:, None] * cell_correlation(w_r, 4, np.arange(-h1, h1 + 1))[None, :])[mask]
    kappa = np.mean(np.conj(leak) * noise)              # the training cells' mean of (leak)* x (noise correlation with the cell)
    assert float(np.mean(np.abs(leak) ** 2)) == pytest.approx(c_w, rel=1e-9) and float(np.mean(np.abs(noise) ** 2)) == pytest.approx(c, rel=1e-9)
    x, wq = roots_genlaguerre(48, n_eff - 1.0)
    g, wq = x / n_eff, wq / wq.sum()

    def first_order(snr_db: float, cross: bool) -> float:
        s = 10.0 ** (snr_db / 10.0)
        one = abs(1.0 - a * np.conj(kappa)) ** 2 if cross else 1.0
        rhs = (a * (1.0 - c) * g - s * (1.0 - a * c_w)) / (1.0 - a * c) + s * one / (1.0 - a * c) ** 2
        return float(ncx2_sf(2.0 * np.maximum(rhs, 0.0), 2, 2.0 * s * one / (1.0 - a * c) ** 2) @ wq)

    need = cfar_snr_for_pd(0.9, st)
    assert need == pytest.approx(12.03, abs=0.01)
    assert first_order(need, False) == pytest.approx(0.879, abs=0.004)                  # what 0.2.43 said at this SNR
    assert first_order(need, True) == pytest.approx(0.9, abs=0.004)
    assert a * abs(kappa) == pytest.approx(0.085, abs=0.005)                            # the term: 8.5 % of the cell's own beat


def test_ghost_targets_enter_the_false_alarm_account():
    """A coherent spur of the chirp is a steady target at SNR + level.  On
    the sourced 12.2 ps TDC (0.2.12) the placeholder's 1 ps of jitter is
    0.08 of a bin and does not break the quantisation up: the spurs sit
    37 dB under the target, and under the human at 5 m (32 chirps) with the
    transmitter at full power into 10 dBi a channel (the sub-array,
    conftest.SUBARRAY: the levels of 0.2.12) a frame holds 1.35 of them, two
    in view at Pd 0.49 and 0.46, and the time engine's frames show them as
    often (6 of 12 looks over six seeds).  Backed off 8 dB to the limit, as
    that radar has to be, the spurs are where they were relative to the
    target and 8 dB closer to the noise: 0.02 a frame.  The default since
    0.2.37 -- one element's 3.5 dBi a channel, the same EIRP -- has the
    target another 6.5 dB closer to the noise (the receive antenna's): 0.002
    a frame, the ghosts 5 dB under the noise.  On the 5 ps placeholder before
    0.2.12 the same 1 ps (0.2 bin) put them 55 dB under the target and added
    nothing.  With the jitter set to zero, under a corner reflector every one
    in view is detected."""
    backed = run_statistical(apply_overrides(RadarConfig(), {"chirp.n_chirps": 32, **SUBARRAY})).cfar
    base = apply_overrides(RadarConfig(), {"chirp.n_chirps": 32, **SUBARRAY, "frontend.tx_backoff_db": 0.0})
    human = run_statistical(base).cfar
    now = run_statistical(apply_overrides(RadarConfig(), {"chirp.n_chirps": 32})).cfar
    assert now["ghost_detections_per_frame"] == pytest.approx(0.0019, abs=0.0003) and now["pd_target"] > 0.999
    assert [g["level_dbc"] for g in now["ghosts"]] == [g["level_dbc"] for g in backed["ghosts"]]
    assert all(g["snr_db"] == pytest.approx(b["snr_db"] - 6.5, abs=0.1) for g, b in zip(now["ghosts"], backed["ghosts"]))
    assert backed["ghost_detections_per_frame"] == pytest.approx(0.021, abs=0.003) and backed["pd_target"] > 0.999
    assert [g["level_dbc"] for g in backed["ghosts"]] == [g["level_dbc"] for g in human["ghosts"]]       # the same spurs
    # 7.85-7.99 dB, not 8: under each ghost lies the target's LO-noise sideband at the ghost's offset, and that follows the target
    # (0.2.31: the floor is read where the ghost sits; the one at -5.3 m, mirrored next to the target, has the least of it)
    assert all(g["snr_db"] == pytest.approx(h["snr_db"] - 7.92, abs=0.08) for g, h in zip(backed["ghosts"], human["ghosts"]))
    assert human["ghosts_vouched"] and human["pd_target"] > 0.999
    assert human["ghost_detections_per_frame"] == pytest.approx(1.35, abs=0.03)
    assert all(-40.0 < g["level_dbc"] < -37.0 for g in human["ghosts"][:3])
    seen = [g for g in human["ghosts"] if g["in_view"] and g["pd"] > 0.4]
    assert len(seen) == 2
    # on the time engine's map too: each is there in about half the frames (Pd 0.49 and 0.46), so count frames.
    # Until 0.2.45 this asked one frame to hold both, which the default seed's frame happened to (a chance of 0.22:
    # 0.2.46 changed what the time engine synthesises beside the chirp curve, the frame's noise with it, and it did not).
    assert all(0.4 < g["pd"] < 0.55 for g in seen)
    hits = 0
    for seed in range(1, 7):
        d = np.array(run_time(base, seed=seed).cfar_detections)
        hits += sum(bool(np.any(np.abs(d[:, 1] - g["range_m"]) < 1.5 * base.range_resolution_m)) for g in seen)
    assert 2 <= hits <= 10, hits                    # 12 looks at 0.47: 5.7 expected, outside 2 ... 10 once in 150 (measured 6)
    assert human["cfar_loss_db"] == pytest.approx(human["snr_pd90_db"] - snr_for_pd(0.9, 1e-4)) and 0.2 < human["cfar_loss_db"] < 1.0
    fine = run_statistical(apply_overrides(base, {"lo.tdc_res_s": 5e-12})).cfar
    assert fine["ghost_detections_per_frame"] < 0.01 and all(g["level_dbc"] < -52.0 for g in fine["ghosts"])
    cfg = apply_overrides(base, {"target.kind": "corner_reflector", "lo.tdc_jitter_s": 0.0})
    strong = run_statistical(cfg).cfar
    view = [g for g in strong["ghosts"] if g["in_view"]]
    assert len(view) >= 2 and all(g["pd"] > 0.95 for g in view) and strong["ghost_detections_per_frame"] == pytest.approx(len(view), abs=0.2)
    # under a corner reflector the floor where a ghost sits is the reflector's LO-noise sideband, 12 dB over the floor next to it
    # (what of it differs chirp to chirp, against the peak on the grid: -61.5 and 74.4 until 0.2.47, which counted
    # the ghosts themselves -- 0.72 of the quantisation without the TDC's jitter -- as noise under them too)
    assert all(g["snr_db"] == pytest.approx(g["level_map_dbc"] - g["floor_dbc"]) and g["level_map_dbc"] == g["level_dbc"] for g in view)
    assert all(g["floor_dbc"] == pytest.approx(-63.4, abs=0.8) for g in view) and strong["snr_look_db"] == pytest.approx(75.2, abs=0.3)
    tm = run_time(cfg)                                                    # the same noise-on curve the search read
    d = np.array(tm.cfar_detections)
    strongest = max(view, key=lambda g: g["level_dbc"])
    assert np.any(np.abs(d[:, 1] - strongest["range_m"]) < 1.5 * cfg.range_resolution_m)
    ideal = run_statistical(apply_overrides(base, {"lo.engine": "ideal"})).cfar
    assert ideal["ghosts"] == [] and ideal["ghost_detections_per_frame"] == 0.0 and not ideal["ghosts_vouched"]


def test_mimo_map_uses_the_multi_look_threshold():
    """The 2 x 4 cube's map is a sum of 8 looks: the statistical engine says
    so, and a noise-only frame of the time engine false-alarms at the exact
    rate (with the single-look factor it would not once in 10^20 cells)."""
    cfg = apply_overrides(RadarConfig(), {"mimo.n_tx": 2, "mimo.n_rx": 4, "chirp.n_chirps": 16, "frontend.tx_power_dbm": -190.0,
                                          "processing.cfar_pfa": 1e-2, "lo.engine": "ideal"})
    s = run_statistical(cfg).cfar
    assert s["n_looks"] == 8 and s["window_half_doppler"] == 3 and s["pfa_with_single_look_factor"] < 1e-6
    assert 0.3e-2 < s["pfa_cell"] < 1.5e-2
    tm = run_time(cfg, phase_noise=False, seed=3)
    pw = 10.0 ** (tm.rd_db / 10.0)
    p = cfg.processing
    n_if = int(cfg.rx.if_bw_hz * cfg.chirp.duration_s * p.range_pad)
    band = np.zeros(pw.shape[1], dtype=bool)
    band[:n_if - 10] = True
    band[pw.shape[1] - (n_if - 10):] = True
    _, det = ca_cfar_2d(pw, p.cfar_guard, p.cfar_train, p.cfar_pfa, n_looks=8)
    clusters = count_clusters(det[:, band])
    assert clusters > 40 and det[:, band].mean() == pytest.approx(s["pfa_cell"], rel=5.0 / math.sqrt(clusters) + 0.05)


def test_time_engine_noise_only_frame_false_alarms_at_the_exact_rate():
    cfg = apply_overrides(RadarConfig(), {"frontend.tx_power_dbm": -190.0, "chirp.n_chirps": 32, "processing.cfar_pfa": 1e-2})
    p = cfg.processing
    s = cfar_statistics(cfg)
    tm = run_time(cfg, phase_noise=False, seed=5)
    pw = 10.0 ** (tm.rd_db / 10.0)
    n_if = int(cfg.rx.if_bw_hz * cfg.chirp.duration_s * p.range_pad)
    edge = p.cfar_guard + p.cfar_train
    band = np.zeros(pw.shape[1], dtype=bool)
    band[:n_if - edge] = True
    band[pw.shape[1] - (n_if - edge):] = True
    _, det = ca_cfar_2d(pw, p.cfar_guard, p.cfar_train, p.cfar_pfa)
    rate = det[:, band].sum() / (pw.shape[0] * band.sum())
    clusters = count_clusters(det[:, band])
    assert clusters > 150 and rate == pytest.approx(s["pfa_cell"], rel=5.0 / math.sqrt(clusters) + 0.02)


# ---------------------------------------------------------------- 0.2.34 (fmcw_radar#44): the statistics stand without the config layer

def test_the_statistics_can_be_vendored_without_the_config_layer(tmp_path):
    """``cfarstats.py`` and ``rd.py`` import nothing of the config layer when
    they load: copied with the three modules they stand on into a package of
    another name, they load and compute -- the 12.03 dB the default radar's
    CA-CFAR needs for Pd 0.9 (Hann windows, range padded four times: 0.28 dB
    over a known noise level), and the 11.80 dB of a map with no window and
    no padding (0.05 dB).  The loss is the map's, not a constant."""
    import ast
    import importlib
    import sys
    from conftest import REPO

    src = REPO / "src" / "fmcw_radar" / "processing"
    for name in ("cfarstats.py", "rd.py"):
        top = [n for n in ast.parse((src / name).read_text()).body if isinstance(n, ast.ImportFrom)]
        assert all(n.level <= 1 for n in top), name                                  # siblings only; the config layer is two dots up
        assert {n.module for n in top if n.level == 1} <= {"detection", "cfar", "windows"}
    pkg = tmp_path / "vend_proc"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    for name in ("cfarstats.py", "rd.py", "cfar.py", "windows.py", "detection.py"):
        (pkg / name).write_text((src / name).read_text())
    sys.path.insert(0, str(tmp_path))
    try:
        cs, rd, win = (importlib.import_module(f"vend_proc.{m}") for m in ("cfarstats", "rd", "windows"))
        assert cs.__file__.startswith(str(tmp_path)) and not any(k.startswith("vend_proc.config") for k in sys.modules)
        cfg = RadarConfig()
        p = cfg.processing
        ours = cs.cfar_statistics_2d(win.window(p.window_doppler, cfg.chirp.n_chirps), p.doppler_pad,
                                     win.range_window(p.window_range, cfg.n_samples, 0), p.range_pad, p.cfar_guard, p.cfar_train, p.cfar_pfa)
        need = cs.cfar_snr_for_pd(0.9, ours)
        bare = cs.cfar_snr_for_pd(0.9, cs.cfar_statistics_2d(win.window("rect", 64), 1, win.window("rect", 512), 1, p.cfar_guard, p.cfar_train, p.cfar_pfa))
        frame = np.exp(2j * np.pi * 0.25 * np.arange(64))[None, :] * np.ones((8, 1))
        assert rd.power_db(rd.doppler_fft(rd.range_fft(frame, "hann"), "hann")).shape == (8, 64)
    finally:
        sys.path.remove(str(tmp_path))
        for k in [k for k in sys.modules if k == "vend_proc" or k.startswith("vend_proc.")]:
            del sys.modules[k]
    assert need == cfar_snr_for_pd(0.9, cfar_statistics(cfg)) == pytest.approx(12.03, abs=0.005)
    assert need - snr_for_pd(0.9, p.cfar_pfa) == pytest.approx(0.28, abs=0.005)
    assert bare == pytest.approx(11.80, abs=0.005) and bare - snr_for_pd(0.9, p.cfar_pfa) == pytest.approx(0.05, abs=0.005)
