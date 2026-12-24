"""The LO's floor where the LO is what limits the map (0.2.47; ROADMAP P2 #6).

Away from a strong target the map's floor is the target's own phase-noise
sideband.  The two engines stood 1 to 2.7 dB apart there, in a direction
that depended on who carried the LO's noise.  Three things, each read here:

* the TDC's quantisation is a pattern on a ramp.  Its input walks the same
  path on every chirp, so as far as nothing dithers it the error repeats:
  it is the ghost targets' row of the map, not noise in the other rows.
  The statistical engine counted all of it as noise in every row.  How
  much repeats is the cycle-accurate run's to say (``pattern_share``);
* the LO's noise does not scallop with the tone.  Against a peak that
  reads low off the grid it stands that much higher; it was added to a
  thermal floor taken against that peak while itself taken against the
  tone at full gain;
* under TDM a Doppler FFT has one transmitter's share of the chirps."""

import dataclasses
import math

import numpy as np
import pytest
from conftest import SUBARRAY

from fmcw_radar.chirp import ChirpEngine, command_train, noisy_chirp, quadratic_reference, quiet_chirp
from fmcw_radar.config import RadarConfig, apply_overrides
from fmcw_radar.engine import run_statistical, run_time
from fmcw_radar.engine.statistical import beat_sideband, cfar_detection, pattern_share, pn_floor_table, ramp_spectra, rd_cell_pn_offset_db
from fmcw_radar.engine.timedomain import beat_frame
from fmcw_radar.lo import PATTERN_TERMS, LOProfile
from fmcw_radar.phase_noise import RangeCorrelation
from fmcw_radar.processing.rd import range_fft
from fmcw_radar.processing.windows import coherent_gain_db, enbw_bins, range_window, window

#: a corner reflector under the full power of 10 dBi a channel: the LO's noise is 10 to 16 dB over the thermal floor
#: everywhere but next to the target
LO_LIMITED = {"chirp.n_chirps": 32, **SUBARRAY, "frontend.tx_backoff_db": 0.0, "target.kind": "corner_reflector"}


def _cfg(**ov):
    return apply_overrides(RadarConfig(), {**LO_LIMITED, **ov})


def _share(cfg, noise=True, n=32):
    chirp = noisy_chirp(cfg, 1, n) if noise else ChirpEngine(cfg).run(noise=False, n_chirps=n)
    return pattern_share(cfg, chirp)


# ------------------------------------------------------------------ the profile's part that differs chirp to chirp
def test_the_varying_profile_takes_a_share_of_the_quantisation_terms_and_nothing_else():
    prof = LOProfile.from_config(RadarConfig())
    quant = sum(prof.components[k] for k in PATTERN_TERMS)
    assert prof.varying(0.0) is prof
    half = prof.varying(0.5)
    np.testing.assert_allclose(half.s_phi, prof.s_phi - 0.5 * quant, rtol=1e-12)
    np.testing.assert_allclose(half.in_record, prof.in_record - 0.5 * quant, rtol=1e-9, atol=1e-300)
    for k, v in prof.components.items():
        np.testing.assert_allclose(half.components[k], v * (0.5 if k in PATTERN_TERMS else 1.0), rtol=1e-12)
    np.testing.assert_allclose(sum(half.components.values()), half.s_phi, rtol=1e-9)
    # all of it gone is the profile without the two terms
    np.testing.assert_allclose(prof.varying(1.0).s_phi, prof.without(*PATTERN_TERMS).s_phi, rtol=1e-9)
    for bad in (-0.1, 1.1):
        with pytest.raises(ValueError, match="share"):
            prof.varying(bad)
    # in band the TDC's quantisation is most of this LO's noise: that is why the share matters at all
    i = int(np.argmin(np.abs(prof.f_hz - 1.0e6)))
    assert 0.6 < quant[i] / prof.s_phi[i] < 0.8
    # a profile without a breakdown has nothing to take a share of
    bare = LOProfile(prof.f_hz, prof.s_phi, prof.carrier_hz, prof.mult, "bare")
    assert bare.varying(0.5) is bare


# ------------------------------------------------------------------ how much repeats: the cycle-accurate run's to say
def test_what_repeats_is_what_nothing_dithers():
    """The default loop: a 12.2 ps TDC with 1 ps of jitter.  Read over 31
    ramps, 0.47 of the quantisation terms is the same on every ramp.
    Without the TDC's jitter 0.72 (the loop's own noise still dithers some);
    with 5 ps of it, or a 5 ps TDC, or one LSB of subtractive dither,
    nothing is left; with the loop's noise off 0.88 -- not all of it, the
    pattern is not exactly periodic in the chirp."""
    seen = {}
    for name, ov, noise in (("default", {}, True), ("no jitter", {"lo.tdc_jitter_s": 0.0}, True),
                            ("2 ps", {"lo.tdc_jitter_s": 2e-12}, True), ("5 ps", {"lo.tdc_jitter_s": 5e-12}, True),
                            ("fine tdc", {"lo.tdc_res_s": 5e-12}, True), ("dither", {"lo.tdc_dither_lsb": 1.0}, True),
                            ("noise off", {"lo.tdc_jitter_s": 0.0}, False)):
        seen[name] = _share(_cfg(**ov), noise)
        assert seen[name]["measured"] and seen[name]["chirps"] == 31 and seen[name]["stderr"] < 0.08, (name, seen[name])
    s = {k: v["share"] for k, v in seen.items()}
    assert s["default"] == pytest.approx(0.47, abs=0.07)
    assert s["no jitter"] == pytest.approx(0.72, abs=0.07)
    assert s["noise off"] == pytest.approx(0.88, abs=0.05)
    assert s["noise off"] > s["no jitter"] > s["default"] > s["2 ps"] > s["5 ps"]
    for name in ("5 ps", "fine tdc", "dither"):
        assert s[name] < 0.1 and abs(seen[name]["raw"]) < 0.15, (name, seen[name])
    # Gaussian dither of sigma on a step Delta leaves this much of the error a function of the input (the textbook
    # sum); with the loop's own noise given 0.36 ps and 12 % taken as never repeating it is what was read to 0.06
    def left(sigma, delta=12.2e-12):
        x = math.hypot(sigma, 0.36e-12) / delta
        return 0.88 * 6.0 / math.pi ** 2 * sum(math.exp(-4.0 * math.pi ** 2 * k * k * x * x) / (k * k) for k in range(1, 40))
    for name, sigma in (("no jitter", 0.0), ("default", 1e-12), ("2 ps", 2e-12), ("5 ps", 5e-12)):
        assert s[name] == pytest.approx(left(sigma), abs=0.06), (name, s[name], left(sigma))


def test_nothing_is_read_where_nothing_cycle_accurate_ran():
    cfg = _cfg(**{"lo.engine": "response"})
    out = pattern_share(cfg, ChirpEngine(cfg).run(noise=False, n_chirps=8))
    assert out["share"] == 0.0 and not out["measured"]
    st = run_statistical(cfg)
    assert st.extras["pattern"] == {"share": 0.0, "measured": False, "chirps": 0, "noise": False}
    assert st.extras["pn_cell_pattern_db"] == 0.0
    # four ramps leave three to compare: not read
    ev = _cfg()
    assert not pattern_share(ev, ChirpEngine(ev).run(noise=True, seed=1, n_chirps=4))["measured"]


def test_a_train_is_as_long_as_it_was_asked_for():
    """The spur search asks for five ramps at least, whatever the frame's
    count.  Until 0.2.47 the command stopped at the frame's while the result
    still said five: the ramps beyond it were read past the end of the
    curve, as an LO without error."""
    cfg = apply_overrides(RadarConfig(), {"chirp.n_chirps": 4})
    f, n_ramp, n_idle = command_train(cfg, 6)
    assert f.size == 6 * (n_ramp + n_idle) and command_train(cfg)[0].size == 4 * (n_ramp + n_idle)
    for res in (ChirpEngine(cfg).run(noise=True, seed=1, n_chirps=6), quadratic_reference(cfg, 1e3, 6)):
        assert res.n_chirps == 6 and res.f_err_dco_hz.size == f.size == res.f_cmd_dco_hz.size
        last = res.f_err_dco_hz[5 * (n_ramp + n_idle):5 * (n_ramp + n_idle) + n_ramp]
        assert np.std(last) > 0.3 * np.std(res.f_err_dco_hz[n_ramp + n_idle:2 * (n_ramp + n_idle)][:n_ramp])
    # every ramp of the spectra has the LO's error on it: the last ones no cleaner than the second
    live = ChirpEngine(cfg).run(noise=True, seed=1, n_chirps=6)
    spec = np.abs(ramp_spectra(cfg, live)) ** 2
    skirt = spec[:, 200:1200].mean(axis=1) / spec.max(axis=1)
    assert skirt.shape == (5,) and skirt.min() > 0.3 * skirt.max()


# ------------------------------------------------------------------ what the map's cells hold
def test_one_chirps_bin_holds_all_of_it_and_a_cell_only_what_varies():
    cfg = _cfg()
    st = run_statistical(cfg)
    pat = st.extras["pattern"]
    assert pat["measured"] and pat["noise"] and pat["share"] == pytest.approx(0.47, abs=0.07)
    prof = LOProfile.from_config(cfg)
    whole = pn_floor_table(cfg, rc=RangeCorrelation(prof, cfg.tau_s()))
    cell = rd_cell_pn_offset_db(cfg)
    for dr, (per_bin, per_cell) in st.pn_floor.items():
        assert per_bin == whole[dr][0]                                     # one chirp: the pattern is on it like the rest
        assert per_cell == pytest.approx(pn_floor_table(cfg, (dr,), rc=RangeCorrelation(prof.varying(pat["share"]), cfg.tau_s()))[dr][1])
        if dr >= 0.5:
            assert -3.0 < per_cell - (per_bin + cell) < -1.0, dr           # 1.7 to 2.3 dB of it was the pattern
    assert st.extras["pn_cell_pattern_db"] == pytest.approx(-1.7, abs=0.35)


def test_the_los_floor_stands_against_the_peak_the_map_shows():
    """A target at 2 m/s reads 1.14 dB low on a 32-chirp grid (2.56 Doppler
    bins), one at rest nothing: the LO's floor against the peak is higher by
    exactly that, as the thermal floor already was."""
    rest, moving = run_statistical(_cfg(**{"target.velocity_mps": 0.0})), run_statistical(_cfg())
    loss = moving.extras["grid_loss_db"] - rest.extras["grid_loss_db"]
    assert loss == pytest.approx(1.11, abs=0.05)
    for key in ("pn_cell_local_dbc", "pn_cell_mean_dbc"):
        assert moving.extras[key] - rest.extras[key] == pytest.approx(loss, abs=1e-6), key
    g0, g1 = rest.cfar["ghosts"], moving.cfar["ghosts"]
    assert g0 and [g["offset_m"] for g in g0] == [g["offset_m"] for g in g1]
    for a, b in zip(g0, g1):
        assert b["pn_floor_dbc"] - a["pn_floor_dbc"] == pytest.approx(loss, abs=1e-6)


def test_under_tdm_a_doppler_fft_has_one_transmitters_chirps():
    one, two = _cfg(), _cfg(**{"mimo.n_tx": 2, "mimo.n_rx": 2})
    assert rd_cell_pn_offset_db(two) == pytest.approx(-coherent_gain_db(window(two.processing.window_doppler, 16)))
    assert rd_cell_pn_offset_db(two) - rd_cell_pn_offset_db(one) == pytest.approx(3.01, abs=0.2)


@pytest.mark.parametrize("name, ov, was", [
    ("the loop, no TDC jitter", {"lo.tdc_jitter_s": 0.0}, 1.9),
    ("the loop as it is", {}, 0.5),
    ("the loop, 5 ps of jitter", {"lo.tdc_jitter_s": 5e-12}, -1.0),
    ("the linearised engine", {"lo.engine": "response"}, -1.1),
    ("two transmitters", {"mimo.n_tx": 2, "mimo.n_rx": 2}, -2.6)])
def test_where_the_lo_limits_the_map_both_engines_read_one_floor(name, ov, was):
    """The scene of ROADMAP P2 #6: away from the target the floor is the
    LO's, 10 to 16 dB over the thermal one.  The map-wide SNR of the time
    engine against the statistical expectation was ``was`` dB off; it is
    within 0.4 dB whoever carries the noise, and so is the floor behind the
    target read four ways out (mean of the four within 0.5 dB, each within 1)."""
    from fmcw_radar.engine.statistical import beat_sideband, pn_floor_local_cell
    from fmcw_radar.processing.rd import LOCAL_FLOOR_BINS, local_noise_floor

    cfg = _cfg(**ov)
    st, tm = run_statistical(cfg), run_time(cfg)
    assert st.extras["pn_cell_mean_dbc"] > -st.extras["snr_cell_on_grid_db"] + 8.0, "the scene is not LO-limited"
    assert tm.snr_cell_db - st.extras["snr_cell_expected_db"] == pytest.approx(0.0, abs=0.4), was
    rc = RangeCorrelation(LOProfile.from_config(cfg).varying(st.extras["pattern"]["share"]), cfg.tau_s())
    sb = beat_sideband(cfg, rc)
    on_grid, thermal = 10.0 ** (st.extras["grid_loss_db"] / 10.0), 10.0 ** (-st.extras["snr_cell_on_grid_db"] / 10.0)
    p = 10.0 ** (np.asarray(tm.rd_db) / 10.0)
    i0, j0 = tm.extras["peak_rc"]
    pad = cfg.processing.range_pad
    diffs = []
    for r in (6.5, 8.0, 10.0, 12.5):
        j = int(np.argmin(np.abs(np.asarray(tm.range_axis_m) - r)))
        on_map = local_noise_floor(p[:, : p.shape[1] // 2], (i0, j), 2, LOCAL_FLOOR_BINS[0] * pad, LOCAL_FLOOR_BINS[1] * pad) / p[i0, j0]
        said = (thermal + on_grid * pn_floor_local_cell(cfg, rc, r, sb)) * 10.0 ** (st.extras["pn_carrier_loss_db"] / 10.0)
        diffs.append(10.0 * math.log10(said / on_map))
    assert max(abs(d) for d in diffs) < 1.0 and abs(float(np.mean(diffs))) < 0.5, diffs


def test_within_a_few_bins_of_the_tone_the_noise_beats_with_the_pattern():
    """What differs chirp to chirp next to a strong tone is not the varying
    noise's own sideband: there the first order is cancelled, and the noise
    beats with the pattern as it does with itself.  ``exp(j (p + n))`` less
    its mean over the noise has the autocorrelation ``exp(R_p - R_p(0))
    [exp(R_n - R_n(0)) - exp(-R_n(0))]``.  Without the TDC's jitter (0.72
    repeats) the time engine's frame, its coherent part taken out, reads
    -70.7 dBc per bin two to six bins from a car; the sideband with the
    cross term -70.4, the noise's own -74.8, the whole LO's -68.7."""
    cfg = apply_overrides(RadarConfig(), {"target.kind": "car", "target.velocity_mps": 0.0, "lo.tdc_jitter_s": 0.0})
    m = cfg.chirp.n_chirps
    chirp = noisy_chirp(cfg, n_chirps=m)
    prof = LOProfile.from_config(cfg)
    share = pattern_share(cfg, chirp, prof)["share"]
    assert share == pytest.approx(0.72, abs=0.07)
    vary = prof.varying(share)
    assert vary.pattern is not None and np.allclose(vary.pattern + vary.s_phi, prof.s_phi, rtol=1e-12)
    assert prof.varying(0.0).pattern is None
    frame, _ = beat_frame(cfg, chirp, noise=False, quantise=False, compress=False, hpf=False, leakage=False, seed=1, n_chirps=m)
    spec = range_fft(frame, cfg.processing.window_range, 1, cfg.n_blank)
    pk = int(np.argmax(np.mean(np.abs(spec) ** 2, axis=0)))
    var = (np.mean(np.abs(spec) ** 2, axis=0) - np.abs(np.mean(spec, axis=0)) ** 2) * m / (m - 1)     # the target is at rest
    tone = float(np.max(np.mean(np.abs(range_fft(frame, cfg.processing.window_range, 16, cfg.n_blank)) ** 2, axis=0)))
    bins = np.arange(2, 7)
    time = float(np.mean(10.0 * np.log10(var[pk + bins] / tone)))
    n = cfg.n_samples
    df = cfg.rx.adc_fs_hz / n
    enbw = enbw_bins(range_window(cfg.processing.window_range, n, cfg.n_blank)) * df

    def level(p):
        return float(np.mean(beat_sideband(cfg, RangeCorrelation(p, cfg.tau_s())).sidelobe_dbc(bins * df, enbw)))

    with_cross, alone, whole = level(vary), level(dataclasses.replace(vary, pattern=None)), level(prof)
    assert time == pytest.approx(with_cross, abs=1.0)
    assert with_cross - alone > 3.0 and whole - with_cross > 1.0
    assert time - alone > 3.0 and whole - time > 0.8


def test_the_cfar_node_reads_the_same_floors_asked_on_its_own():
    """``cfar_detection`` builds its own range correlation when it is not
    handed the engine's: the same varying profile, or the ghosts' floors
    (and their detections per frame) would be the whole LO's again."""
    cfg = _cfg(**{"lo.tdc_jitter_s": 0.0})
    st = run_statistical(cfg)
    alone = cfar_detection(cfg, st)
    assert st.extras["pattern"]["share"] > 0.6
    assert [g["floor_dbc"] for g in alone["ghosts"]] == pytest.approx([g["floor_dbc"] for g in st.cfar["ghosts"]], abs=1e-9)
    assert alone["ghost_detections_per_frame"] == pytest.approx(st.cfar["ghost_detections_per_frame"], abs=1e-12)
    whole = cfar_detection(cfg, st, RangeCorrelation(LOProfile.from_config(cfg), cfg.tau_s()))
    view = [(a, w) for a, w in zip(alone["ghosts"], whole["ghosts"]) if a["in_view"]]
    assert view and all(1.5 < w["floor_dbc"] - a["floor_dbc"] < 4.0 for a, w in view)          # 0.72 of the quantisation: 3 dB of the floor


def test_the_quiet_run_beside_a_noise_file_is_made_once():
    """Under a noise file the share is read on the frame's ramps with the
    loop's noise off -- a run the engine did not make before 0.2.47 (three
    ramps were enough).  It is kept like the noise-on one, so a sweep over
    such a config makes it once: the same object back, and bit for bit the
    run made afresh."""
    cfg = _cfg()
    a = quiet_chirp(cfg, 9)
    assert quiet_chirp(cfg, 9) is a and quiet_chirp(apply_overrides(cfg, {"target.range_m": 7.0}), 9) is a
    fresh = ChirpEngine(cfg).run(noise=False, n_chirps=9)
    assert not a.noise and a.n_chirps == 9 and np.array_equal(a.f_err_dco_hz, fresh.f_err_dco_hz)
    assert quiet_chirp(cfg, 8) is not a and quiet_chirp(apply_overrides(cfg, {"lo.tdc_res_s": 5e-12}), 9) is not a
    assert noisy_chirp(cfg, n_chirps=9) is not a and noisy_chirp(cfg, n_chirps=9).noise

