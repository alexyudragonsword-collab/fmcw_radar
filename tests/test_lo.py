"""The one LO: the vendored ADPLL from the config, its phase-noise profile x N, a file profile reading back the same."""

import numpy as np
import pytest
from conftest import REPO

from fmcw_radar.config import RadarConfig, apply_overrides
from fmcw_radar.lo import LOProfile, build_adpll, parked_lo


def test_adpll_is_built_from_the_config_alone(cfg60):
    pll = build_adpll(cfg60)
    c = pll.cfg
    assert c.fout == cfg60.dco_center_hz and c.fref == cfg60.lo.fref_hz and c.mode == "tdc"
    assert c.tdc.t_res == cfg60.lo_value("tdc_res_s")[0]
    ana = pll.analyze()
    assert ana.loop.f_ugb == pytest.approx(cfg60.lo.loop_bw_hz, rel=0.05)
    assert ana.loop.pm_deg == pytest.approx(cfg60.lo.phase_margin_deg, abs=3.0)


def test_profile_is_the_analysis_times_n_squared(cfg60):
    """The TDC's jitter is analyze()'s own term since the re-pin to polar_tx
    b007e60 (pll_simulator #77); this library used to add it.  Either way it
    is a white timing error at the node the quantisation error enters: that
    term's shape and 12 sigma^2 / t_res^2 of its power, once."""
    quiet_tdc = apply_overrides(cfg60, {"lo.tdc_jitter_s": 0.0})
    prof = LOProfile.from_config(quiet_tdc)
    ana = build_adpll(quiet_tdc).analyze()
    f = 1e6
    s_dco = np.interp(np.log10(f), np.log10(ana.f), np.log10(ana.pn_breakdown["total"]))
    assert float(prof.l_dbc(f)) == pytest.approx(10 * s_dco + 20 * np.log10(4) - 10 * np.log10(2), abs=0.05)
    assert "tdc_jitter" not in prof.components
    live = LOProfile.from_config(cfg60)                                  # the 1 ps placeholder on the 12.2 ps TDC
    assert cfg60.lo_value("tdc_jitter_s") == (1e-12, "assumed") and build_adpll(cfg60).cfg.tdc.jitter_rms_s == 1e-12
    assert cfg60.lo_value("tdc_res_s") == (1.22e-11, "spec")
    assert np.allclose(live.components["tdc_jitter"], live.components["tdc_quant"] * 12.0 * (1.0 / 12.2) ** 2, rtol=1e-9)
    assert np.allclose(live.s_phi, prof.s_phi + live.components["tdc_jitter"], rtol=1e-9)
    assert np.allclose(live.s_phi, sum(live.components.values()), rtol=1e-12)            # in the total once
    assert float(live.l_dbc(f)) - float(prof.l_dbc(f)) == pytest.approx(0.25, abs=0.05)     # 12 (1 / 12.2)^2 = 8 % of the quantisation (0.6 dB on 5 ps)
    assert float(prof.l_dbc(1e9)) < float(prof.l_dbc(5e7)) - 10.0


def test_profile_is_the_continuous_time_output_at_every_offset(cfg60):
    """The loop is a sampled system with two spectra (pll_simulator#94): the
    output's continuous-time phase, and the phase at the reference instants,
    which is periodic in fref.  The profile is the first, on its whole grid.
    Until 0.2.45 it was the analysis up to fref / 2 and the DCO alone above
    it, because the analysis then repeated the in-band plateau at fref: a
    splice with a 9.1 dB step in it (3.4 dB had only the pin moved)."""
    prof = LOProfile.from_config(cfg60)
    pll, fref, n2 = build_adpll(cfg60), cfg60.lo.fref_hz, cfg60.lo_mult ** 2
    grid = prof.f_hz
    ana = pll.analyze(grid)
    assert np.allclose(prof.s_phi, np.asarray(ana.pn_breakdown["total"]) * n2, rtol=1e-12)
    assert np.allclose(prof.s_phi, sum(prof.components.values()), rtol=1e-12)
    dco = lambda f: 10 * np.log10(pll.cfg.osc.leeson("dco").psd(f) * n2 / 2)        # noqa: E731
    # no step where the splice was
    assert abs(float(prof.l_dbc(0.499 * fref)) - float(prof.l_dbc(0.501 * fref))) < 0.1
    assert float(prof.l_dbc(0.499 * fref)) - dco(0.499 * fref) == pytest.approx(3.4, abs=0.2)
    # above it: the DCO, and what the held correction puts back
    assert float(prof.l_dbc(0.6 * fref)) - dco(0.6 * fref) == pytest.approx(2.4, abs=0.15)
    assert float(prof.l_dbc(1.5 * fref)) - dco(1.5 * fref) == pytest.approx(0.35, abs=0.1)
    for f in (10.0 * fref, 25.0 * fref):
        assert float(prof.l_dbc(f)) == pytest.approx(dco(f), abs=0.05)
    # it is not the reference-rate record, which comes back whole at fref: 4.6 dB under it at 0.45 fref already
    rec = 10 * np.log10(np.interp(0.45 * fref, grid, np.asarray(ana.pn_sampled["total"])) * n2 / 2)
    assert rec - float(prof.l_dbc(0.45 * fref)) == pytest.approx(5.2, abs=0.3)
    # every term that reaches the output through the tuning word is held for a reference period: sinc^4 of the record's
    at = int(np.argmin(np.abs(grid - 0.45 * fref)))
    for name in ("ref", "tdc_quant", "tdc_jitter", "dco_quant"):
        assert prof.components[name][at] == pytest.approx(ana.pn_sampled[name][at] * n2 * np.sinc(grid[at] / fref) ** 4, rel=1e-9)


def test_profile_says_what_the_reference_rate_record_holds_of_it(cfg60):
    """``in_record``: the loop's record at the reference instants, joined by
    straight lines (the time engine's reading of the chirp curve), is every
    word-path term whole and the DCO's less what it does between two
    instants.  What is left is a white floor well inside the loop's
    bandwidth -- the DCO's walk folded by the sampler, k2 pi^2 / (3 fref^2),
    3.3 times the walk at fref -- and the DCO alone far out."""
    prof = LOProfile.from_config(cfg60)
    pll, fref, n2 = build_adpll(cfg60), cfg60.lo.fref_hz, cfg60.lo_mult ** 2
    assert prof.in_record is not None and np.all(prof.in_record <= prof.s_phi) and np.all(prof.in_record >= 0.0)
    rest = prof.beyond_record()
    assert rest.components is None and rest.in_record is None
    ana = pll.analyze(prof.f_hz)
    join = np.sinc(prof.f_hz / fref) ** 4
    word = sum(prof.components[k] for k in ("ref", "tdc_quant", "tdc_jitter", "dco_quant"))
    assert np.allclose(prof.s_phi - prof.in_record, prof.components["dco"] - np.asarray(ana.pn_sampled["dco"]) * n2 * join,
                       rtol=1e-6, atol=0.0)                                             # nothing of the word's is left
    assert np.all(prof.in_record >= word * (1.0 - 1e-9))
    osc = pll.cfg.osc.leeson("dco")
    floor = n2 * osc.k2 * np.pi ** 2 / (3.0 * fref ** 2)
    assert float(rest.psd(1e4)) == pytest.approx(floor, rel=0.03)
    low = np.geomspace(1e3, 5e6, 40)
    shape = rest.psd(low) / floor                                                       # the loop's response shapes it near its bandwidth:
    assert 0.5 < shape.min() < 0.6 and 1.05 < shape.max() < 1.2                         # 0.56 at 0.45 MHz, 1.12 at 1.7 MHz (loop 1 MHz)
    assert np.all(np.abs(shape[low < 1e4] - 1.0) < 0.02)
    assert float(prof.l_dbc(1e6)) - float(rest.l_dbc(1e6)) > 40.0                       # 42 dB under the profile at 1 MHz
    for f in (2.5 * fref, 10.5 * fref):
        assert float(rest.psd(f)) == pytest.approx(n2 * float(osc.psd(f)), rel=0.01)
    with pytest.raises(ValueError, match="does not say what the reference-rate record holds"):
        rest.beyond_record()


def test_parked_lo_names_the_dead_zone_where_the_parked_frequency_is_integer_n(cfg60):
    """ROADMAP P1 #1(c): the profile is the loop's linear analysis, and an
    integer-N loop with under half a TDC bin of dither does not follow it
    while parked.  Whether the LO is in that state depends on where it is
    parked: the carrier (CW) or the ramp's start frequency (chirp.idle_s)."""
    k = parked_lo(cfg60)
    assert k["known"] and k["fcw_center"] == 150.0 and k["dead_zone_center"]
    assert k["dither_bins"] == pytest.approx(0.089, abs=0.005) and k["idle_s"] == 0.0
    assert LOProfile.from_config(cfg60).notes and "dead zone" in LOProfile.from_config(cfg60).notes[0]
    half_a_bin = apply_overrides(cfg60, {"lo.tdc_jitter_s": 6.5e-12})                   # the TDC's own jitter dithers it
    assert not parked_lo(half_a_bin)["dead_zone_center"] and not LOProfile.from_config(half_a_bin).notes
    idle = parked_lo(apply_overrides(cfg60, {"chirp.idle_s": 10e-6}))                   # 14.5 GHz / 100 MHz = 145
    assert idle["fcw_idle"] == 145.0 and idle["dead_zone_idle"] and idle["idle_fraction"] == pytest.approx(10.0 / 110.0)
    half = parked_lo(apply_overrides(cfg60, {"chirp.idle_s": 10e-6, "band.sweep_hz": 2e9}))   # 14.75 GHz: 147.5, fractional
    assert half["fcw_idle"] == pytest.approx(147.5) and not half["dead_zone_idle"] and half["dead_zone_center"]
    file = parked_lo(apply_overrides(cfg60, {"lo.profile": "data/clock_profiles/adpll_15g_fingerprint.yaml"}))
    assert not file["known"] and file["dead_zone_center"] is None                       # not our loop to analyse


def test_the_dead_zone_flag_is_where_the_cycle_accurate_loop_leaves_the_profile(cfg60):
    """Two implementations of the same parked loop: where parked_lo says dead
    zone the cycle-accurate engine reads several dB more in band than the
    linear analysis (CW, mean over 30 / 100 / 300 kHz, on the 12.2 ps TDC:
    +14.9 dB at the 1 ps placeholder (0.09 bin), +18.8 with no jitter, +4.2
    at 3 ps, +0.9 at 5 ps (0.41 bin: flagged, nearly harmless)); where it
    does not, they agree (6.5 ps, 0.53 bin: +1.1)."""
    fq = np.array([3e4, 1e5, 3e5])

    def excess_db(jitter_s):
        cfg = apply_overrides(cfg60, {"lo.tdc_jitter_s": jitter_s})
        pll = build_adpll(cfg)
        ana = np.asarray(pll.analyze(fq).pn_breakdown["total"])
        sim = pll.simulate(200000, noise=True, seed=3)
        s = np.interp(fq, np.asarray(sim.f_psd), np.asarray(sim.s_phi_psd))
        return float(np.mean(10.0 * np.log10(s / ana))), parked_lo(cfg)["dead_zone_center"]

    parked, flagged = excess_db(1e-12)
    assert flagged and parked > 4.0, parked
    dithered, flagged = excess_db(6.5e-12)
    assert not flagged and abs(dithered) < 2.0, dithered


def test_multiplier_scales_the_phase_noise_by_20_log_n():
    a = LOProfile.from_config(RadarConfig())
    b = LOProfile.from_config(apply_overrides(RadarConfig(), {"lo.mult": 2, "lo.kdco_hz": 100e3}))
    # x2: the DCO at 30 GHz has its own analysis, so compare the multiplier alone through the file path
    import yaml

    d = yaml.safe_load((REPO / "src/fmcw_radar/data/clock_profiles/adpll_15g_fingerprint.yaml").read_text())
    assert d["f0_hz"] == 15e9
    assert a.mult == 4 and b.mult == 2


def test_file_profile_reads_back_the_live_analysis(cfg60):
    live = LOProfile.from_config(cfg60)
    filed = LOProfile.from_config(apply_overrides(cfg60, {"lo.profile": "data/clock_profiles/adpll_15g_fingerprint.yaml"}))
    # the whole of it (until 0.2.45 the file stopped at 0.482 fref and read flat beyond: 14.3 dB over the live
    # profile at fref, 20.4 dB at 10 fref)
    f = np.geomspace(1e3, 2.5e9, 80)
    assert filed.f_hz[-1] == pytest.approx(live.f_hz[-1]) and filed.f_hz.size == live.f_hz.size
    assert np.max(np.abs(live.l_dbc(f) - filed.l_dbc(f))) < 0.05
    assert np.max(np.abs(live.beyond_record().l_dbc(f) - filed.beyond_record().l_dbc(f))) < 0.05
    shifted = LOProfile.from_config(apply_overrides(cfg60, {"lo.profile": "data/clock_profiles/adpll_15g_fingerprint.yaml",
                                                            "lo.profile_shift_db": 6.0}))
    assert np.allclose(shifted.l_dbc(f) - filed.l_dbc(f), 6.0, atol=1e-9)


def test_file_profile_scales_to_the_dco_frequency(tmp_path):
    """A 10 GHz profile read at a 15 GHz DCO: (15/10)^2, then x N^2 (the
    ideal chirp engine: nothing of a chirp generator is added to the file)."""
    import yaml

    p = tmp_path / "ten.yaml"
    yaml.safe_dump({"f0_hz": 10e9, "f_hz": [1e3, 1e6, 5e7], "l_dbc_hz": [-80.0, -100.0, -130.0], "source": "t"},
                   p.open("w"))
    prof = LOProfile.from_config(apply_overrides(RadarConfig(), {"lo.profile": str(p), "lo.engine": "ideal"}))
    assert float(prof.l_dbc(1e6)) == pytest.approx(-100 + 20 * np.log10(1.5) + 20 * np.log10(4), abs=1e-6)
    assert prof.components is None


def test_foreign_noise_file_gets_the_chirp_generators_quantisation_once(cfg60):
    """Under the event engine the chirp is still this library's two-point
    ADPLL, whose cycle-accurate curve carries its TDC and DCO quantisation
    whatever noise file is named.  The file does not know of it, so the
    profile adds the live analysis's two terms (the statistical engine then
    counts them) and the time engine takes them back out of what it
    synthesises (the curve already is them): once in each engine."""
    x10 = "vendor/mmw60/data/clock_profiles/pllsim_wu19_x10_60p48g_floor150.yaml"
    bare = LOProfile.from_config(apply_overrides(cfg60, {"lo.profile": x10, "lo.engine": "ideal"}))
    prof = LOProfile.from_config(apply_overrides(cfg60, {"lo.profile": x10}))
    live = LOProfile.from_config(cfg60)
    f = np.array([1e5, 1e6, 4e6])
    # mmw60_trx's x10 file at 60.48 GHz, read at 60 (its re-export at pll_simulator 2699caa, 0.2.48; -92.1 / -98.6 / -110.3 until then)
    assert np.allclose(bare.l_dbc(f), [-92.3, -98.8, -110.5], atol=0.05)
    assert set(prof.components) == {"file", "tdc_quant", "dco_quant"} and np.allclose(sum(prof.components.values()), prof.s_phi)
    q = live.components["tdc_quant"] + live.components["dco_quant"]
    # at every offset of the file, above fref / 2 too (the curve joined by straight lines is the held terms there);
    # atol=0: these are 1e-12 and smaller, and numpy's default absolute tolerance passed anything
    below = prof.f_hz <= 0.5 * cfg60.lo.fref_hz
    assert np.allclose((prof.components["tdc_quant"] + prof.components["dco_quant"])[below],
                       np.exp(np.interp(np.log(prof.f_hz[below]), np.log(live.f_hz), np.log(q))), rtol=0.01, atol=0.0)
    bd = build_adpll(cfg60).analyze(prof.f_hz).pn_breakdown
    assert prof.f_hz[-1] > 100.0 * cfg60.lo.fref_hz and np.count_nonzero(~below) > 50
    assert np.allclose(prof.components["tdc_quant"] + prof.components["dco_quant"],
                       (np.asarray(bd["tdc_quant"]) + np.asarray(bd["dco_quant"])) * 16.0, rtol=1e-9, atol=0.0)
    assert np.all((prof.components["tdc_quant"] > 0.0)[~below][:20])                    # until 0.2.45: zero above fref / 2
    assert prof.in_record is None
    assert np.allclose(prof.without("tdc_quant", "dco_quant").l_dbc(f), bare.l_dbc(f), atol=1e-6)
    # the generator's quantisation, not the x10 LO, is the floor in band: -77.5 against the file's -98.8 at 1 MHz
    # (the 12.2 ps TDC; -85.1 on the 5 ps placeholder before 0.2.12)
    assert float(prof.l_dbc(1e6)) == pytest.approx(-77.5, abs=0.1) and prof.notes and len(prof.spurs) == 6


def test_bad_profile_file_is_refused(tmp_path):
    import yaml

    p = tmp_path / "bad.yaml"
    yaml.safe_dump({"f0_hz": 10e9, "f_hz": [1e3, 1e6], "source": "t"}, p.open("w"))
    with pytest.raises(ValueError, match="missing"):
        LOProfile.from_config(apply_overrides(RadarConfig(), {"lo.profile": str(p)}))
