"""The noise figure read off the receiver's NF-vs-gain figure (frontend.nf_from, 0.2.38; fmcw_radar#50).

The 60 GHz receiver's datasheet gives the noise figure twice: a typical 12 dB in its table, and a curve against the
programmed gain in its Figure 7-2, read at five gains.  ``nf_from: table`` (the default) keeps the table value at
every gain; ``figure`` reads the curve's point at the config's gain and refuses a gain between the points.  The three
bundled configs jcas60 asked for are the sub-array radar at 36 dB with the figure's NF; nothing else of the
sub-array radar may move."""

import math

import pytest

from fmcw_radar import guispec as g
from fmcw_radar import report as rpt
from fmcw_radar import sources
from fmcw_radar.config import RadarConfig, apply_overrides, load_config
from fmcw_radar.link import link_budget
from fmcw_radar.link.leakage import isolation_for_snr_loss
from fmcw_radar.vendor import spec_sources as ss

FIG = {"frontend.nf_from": "figure"}
SUB = "configs/radar_60g_sensing_subarray.yaml"
G36 = ("radar_60g_subarray_g36", "radar_60g_subarray_g36_x10lo", "radar_60g_subarray_g36_x10lo_leakage")
X10 = "vendor/mmw60/data/clock_profiles/pllsim_wu19_x10_60p48g_floor150.yaml"
ADDED = {
    "radar_60g_subarray_g36": {"frontend.rx_gain_db": 36.0, "frontend.nf_from": "figure"},
    "radar_60g_subarray_g36_x10lo": {"frontend.rx_gain_db": 36.0, "frontend.nf_from": "figure", "lo.profile": X10},
    "radar_60g_subarray_g36_x10lo_leakage": {"frontend.rx_gain_db": 36.0, "frontend.nf_from": "figure", "lo.profile": X10,
                                             "leakage.enabled": True, "rx.hpf_corner_hz": 200e3, "rx.hpf_order": 2},
}


def test_the_figure_entries_are_the_shared_figure_point_for_point():
    fig = ss.value("rx60.radar_iwr6843_fig7_2")
    got = sources.nf_figure("60g_sensing")
    assert list(got) == [float(x) for x in fig["gain_db"]] == list(g.NF_FIGURE_GAINS)
    for (gain, e), nf in zip(got.items(), fig["nf_db"]):
        assert e.value == nf and e.source == "spec" and e.unit == "dB"
        assert e.upstream == f"spec_sources:rx60.radar_iwr6843_fig7_2#nf_db@gain_db={gain:g}"
    assert sources.nf_figure("77g_automotive") == {}


def test_the_default_still_reads_the_table_at_every_gain():
    cfg = RadarConfig()
    assert cfg.frontend.nf_from == "table" and cfg.frontend_value("nf_db") == (12.0, "spec")
    assert cfg.nf_entry().key == "60g_sensing.nf_db"
    for gain in (30.0, 37.0, 48.0):
        assert apply_overrides(cfg, {"frontend.rx_gain_db": gain}).frontend_value("nf_db") == (12.0, "spec")


@pytest.mark.parametrize("i", range(5))
def test_figure_reads_the_point_at_the_gain_and_both_curves_agree(i):
    """The NF and the in-band compression point come off the same figure at
    the same gain: the compression point by the 1 dB-per-dB rule the library
    already applies, which lands on the figure's own reading."""
    fig = ss.value("rx60.radar_iwr6843_fig7_2")
    gain = float(fig["gain_db"][i])
    cfg = apply_overrides(RadarConfig(), {**FIG, "frontend.rx_gain_db": gain})
    assert cfg.frontend_value("nf_db") == (fig["nf_db"][i], "spec")
    assert cfg.p1db_inband() == (fig["p1db_inband_dbm"][i], "spec")
    assert g.resolve(cfg, "frontend.nf_db") == (fig["nf_db"][i], "spec", f"60g_sensing.nf_figure_g{gain:g}_db")
    assert link_budget(cfg).inputs["nf_db"] == (fig["nf_db"][i], "spec")


def test_figure_refuses_what_it_cannot_read():
    with pytest.raises(ValueError, match="read at 30, 36, 40, 44, 48 dB .*rx_gain_db is 37 dB; no interpolation"):
        apply_overrides(RadarConfig(), {**FIG, "frontend.rx_gain_db": 37.0})
    with pytest.raises(ValueError, match="no noise figure against gain is read for band '77g_automotive'"):
        g.values_to_config({**g.band_switch({}, "77g_automotive"), **FIG})
    with pytest.raises(ValueError, match="frontend.nf_from must be one of"):
        apply_overrides(RadarConfig(), {"frontend.nf_from": "curve"})


def test_a_typed_noise_figure_is_the_configs_own_and_the_switch_steps_aside():
    """As every other front-end field: a set value is the config's claim
    (tag ``config``), whatever the switch says -- the switch only chooses
    what stands behind an empty field, so the page greys it out then.  Even
    at a gain the figure is not read at: there is nothing to look up."""
    typed = apply_overrides(RadarConfig(), {**FIG, "frontend.nf_db": 9.0, "frontend.rx_gain_db": 37.0})
    assert typed.frontend_value("nf_db") == (9.0, "config")
    same = {"frontend.nf_db": 9.0, "frontend.rx_gain_db": 36.0}
    assert link_budget(apply_overrides(RadarConfig(), {**same, **FIG})) == link_budget(apply_overrides(RadarConfig(), same))
    assert g.inert({"frontend.nf_db": 9.0})["frontend.nf_from"] == [{"path": "frontend.nf_db", "op": "in", "value": [None]}]
    assert "frontend.nf_from" not in g.inert({})


def test_the_page_greys_out_figure_where_the_config_would_refuse_it():
    assert g.refused_choices({}) == {}
    assert g.refused_choices({"frontend.rx_gain_db": 37.0}) == {"frontend.nf_from": ["figure"]}
    assert g.refused_choices(g.band_switch({}, "77g_automotive")) == {"frontend.nf_from": ["figure"]}
    assert g.band_switch(FIG, "77g_automotive")["frontend.nf_from"] == "table"
    assert g.band_switch({"frontend.nf_from": "table"}, "77g_automotive")["frontend.nf_from"] == "table"
    assert g.tags({**FIG, "frontend.rx_gain_db": 36.0})["frontend.nf_db"] == "spec"
    assert g.tags({**FIG, "frontend.rx_gain_db": 36.0, "frontend.nf_db": 12.2})["frontend.nf_db"] == "spec"     # the figure's own number
    assert g.tags({**FIG, "frontend.rx_gain_db": 36.0, "frontend.nf_db": 12.0})["frontend.nf_db"] == "assumed"
    assert g.values_to_config({**FIG, "frontend.rx_gain_db": 36.0, "frontend.nf_db": 12.2}).frontend.nf_db is None


@pytest.mark.parametrize("name", G36)
def test_each_bundled_config_is_the_subarray_radar_plus_named_fields(name):
    cfg = load_config(f"configs/{name}.yaml")
    assert {d["path"]: d["b"] for d in g.diff(load_config(SUB), cfg)} == ADDED[name]
    b = link_budget(cfg)
    assert {k: b.inputs[k] for k in ("tx_power_dbm", "tx_backoff_db", "tx_gain_dbi", "rx_gain_dbi", "rx_gain_db", "nf_db",
                                     "p1db_inband_dbm")} == {
        "tx_power_dbm": (12.0, "spec"), "tx_backoff_db": (8.0, "config"), "tx_gain_dbi": (10.0, "config"),
        "rx_gain_dbi": (10.0, "config"), "rx_gain_db": (36.0, "config"), "nf_db": (12.2, "spec"), "p1db_inband_dbm": (-30.0, "spec")}
    assert (cfg.target.kind, cfg.target.range_m, b.rcs_dbsm) == ("human", 5.0, link_budget(load_config(SUB)).rcs_dbsm)


def test_the_gain_step_moves_only_what_reads_the_gain_or_the_noise_figure():
    """What jcas60 will hold bit for bit against the sub-array report: the
    sections that read neither the receive gain nor the noise figure."""
    a, b = rpt.build(load_config(SUB)), rpt.build(load_config("configs/radar_60g_subarray_g36.yaml"))
    for sec in ("radar", "target", "phase_noise", "chirp", "nonlinearity", "angle"):
        assert a[sec] == b[sec], sec
    assert a["compliance"]["eirp_dbm"] == b["compliance"]["eirp_dbm"]
    assert b["detection"]["snr_cell_db"] < a["detection"]["snr_cell_db"]


def test_the_snr_step_is_the_noise_figure_plus_the_quantisation_it_uncovers():
    """jcas60 expected -0.2 dB (the NF, 12.0 -> 12.2); it is -0.29 at 12 bits.
    The rest is the ADC: 4 dB less gain brings the thermal noise 4 dB nearer
    the quantisation floor.  With the quantisation out of the way (20 bits)
    the step is the noise figure's, and nothing else."""
    sub, g36 = load_config(SUB), load_config("configs/radar_60g_subarray_g36.yaml")
    a, b = link_budget(sub), link_budget(g36)
    assert a.snr_cell_db - b.snr_cell_db == pytest.approx(0.29, abs=0.01)
    assert b.quant_share_db > 2.0 * a.quant_share_db
    a20, b20 = (link_budget(apply_overrides(c, {"rx.adc_bits": 20})) for c in (sub, g36))
    assert a20.snr_cell_db - b20.snr_cell_db == pytest.approx(0.2, abs=0.005)
    assert b.ps_adc_dbm - a.ps_adc_dbm == pytest.approx(-4.0, abs=1e-9)


def test_without_the_high_pass_the_isolation_needed_drops_by_the_gain_step():
    """In-band compression is a fixed level at the output: 4 dB less gain
    lets the leakage 4 dB higher at the input -- exactly, once the
    quantisation is out of the way (at 12 bits it is 3.5 dB).  With the
    high-pass the leakage meets the out-of-band point, which the gain does
    not move: the isolation needed stays (at 12 bits +0.5 dB, the
    quantisation share again)."""
    leak = load_config("configs/radar_60g_subarray_g36_x10lo_leakage.yaml")
    old = apply_overrides(load_config(SUB), {"leakage.enabled": True, "rx.hpf_corner_hz": 200e3, "rx.hpf_order": 2})
    no_hpf = {"rx.hpf_corner_hz": 0.0, "rx.adc_bits": 20}
    d = isolation_for_snr_loss(apply_overrides(old, no_hpf)) - isolation_for_snr_loss(apply_overrides(leak, no_hpf))
    assert d == pytest.approx(4.0, abs=0.05)
    hpf20 = {"rx.adc_bits": 20}
    assert isolation_for_snr_loss(apply_overrides(leak, hpf20)) == pytest.approx(isolation_for_snr_loss(apply_overrides(old, hpf20)), abs=0.01)
    assert math.isfinite(isolation_for_snr_loss(leak))
