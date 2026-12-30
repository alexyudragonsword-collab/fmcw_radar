"""The map's CA-CFAR with a table of targets on it (fmcw_radar#58): the other
targets in each one's cell and training cells.  The closed form
(``processing.scenecfar``) against a Monte Carlo of the map itself and
against the time engine's frame of the same table."""

import json
import math
from pathlib import Path

import numpy as np
import pytest

from fmcw_radar.config import apply_overrides, load_config
from fmcw_radar.engine import run_statistical
from fmcw_radar.engine.statistical import leakage_squeeze, scene_cfar
from fmcw_radar.engine.timedomain import run_time
from fmcw_radar.link.budget import link_budget, with_compression
from fmcw_radar.phase_noise import RangeCorrelation
from fmcw_radar.processing.cfarstats import cfar_form_2d, cfar_pd, cfar_statistics, cfar_statistics_2d, tone_response, training_mask
from fmcw_radar.processing.scenecfar import PHASE_DRAWS, PHASE_DRAWS_MAX, PHASE_SE_TARGET, block_se, phase_sets
from fmcw_radar.processing.windows import window
from fmcw_radar.report import build, to_markdown

REPO = Path(__file__).resolve().parent.parent
ROW_A = REPO / "configs" / "radar_60g_subarray_g36_x10lo.yaml"
# a target with a wall 0.5 m beside the line of sight: the path over the wall on one leg is 3 dB stronger and 1.3
# range cells further, the path over it on both legs weaker and 2.6 cells further (jcas60's scene, fmcw_radar#58)
WALL = [{"kind": "custom", "range_m": 5.055749, "velocity_mps": 1.980581, "rcs_dbsm": -6.703633},
        {"kind": "custom", "range_m": 5.105197, "velocity_mps": 1.961161, "rcs_dbsm": -15.472002}]
PRIMARY = {"target.kind": "custom", "target.range_m": 5.0063, "target.velocity_mps": 2.0, "target.rcs_dbsm": -9.978125}
# the same wall as jcas60 writes it since 0.2.41 (ranges at the first chirp): every target 6.4 mm nearer on the grid,
# and the target's ceiling at any phase is 0.91 instead of 1 -- "Pd 0.9 needs" goes from +5.5 to +16 dB
WALL_NOW = [{"kind": "custom", "range_m": 5.04951, "velocity_mps": 1.980581, "rcs_dbsm": -6.725083},
            {"kind": "custom", "range_m": 5.09902, "velocity_mps": 1.961161, "rcs_dbsm": -15.493036}]
PRIMARY_NOW = {"target.kind": "custom", "target.range_m": 5.0, "target.velocity_mps": 2.0, "target.rcs_dbsm": -10.0}


@pytest.fixture(scope="module")
def base():
    return apply_overrides(load_config(ROW_A), {"chirp.n_chirps": 16})       # a short frame: the Monte Carlo's maps are a quarter the size


@pytest.fixture(scope="module")
def wall(base):
    cfg = apply_overrides(base, {**PRIMARY, "extra_targets": WALL})
    scene, kept = scene_cfar(cfg)
    assert kept == [0, 1, 2]
    return cfg, scene


def test_the_forms_pd_is_cfar_pd_when_the_cells_hold_a_tone_standing_on_the_cell():
    for looks in (1, 4):
        wd, wr = window("hann", 32), window("hann", 128)
        st = cfar_statistics_2d(wd, 1, wr, 4, 2, 8, 1e-4, looks)
        form = cfar_form_2d(wd, 1, wr, 4, 2, 8, 1e-4, looks)
        mask = training_mask(2, 8, (32, 512))
        h0, h1 = mask.shape[0] // 2, mask.shape[1] // 2
        field = np.concatenate([[1.0], (tone_response(wd, 1, np.arange(-h0, h0 + 1))[:, None] * tone_response(wr, 4, np.arange(-h1, h1 + 1))[None, :])[mask]])
        snr_db = np.array([-5.0, 6.0, 11.0, 14.0, 25.0])
        s = looks * 10.0 ** (snr_db / 10.0)
        assert form.pd(s[:, None] * form.coords(field)[None, :]) == pytest.approx(cfar_pd(snr_db, st), abs=1e-12)
    # ten times the field in the training cells (20 dB: the threshold above the cell itself): hardly ever over; and
    # the whole field stronger: more often
    more = np.concatenate([field[:1], 10.0 * field[1:]])
    assert form.pd(s[2] * form.coords(more)) < 0.01 < form.pd(s[2] * form.coords(field)) < form.pd(2.0 * s[2] * form.coords(field))


def test_the_phase_sets_keep_the_target_at_zero_and_fill_the_circle():
    ph = phase_sets(5, 2)
    assert ph.shape == (PHASE_DRAWS, 5) and np.all(ph[:, 2] == 0.0)
    for j in (0, 1, 3, 4):
        assert abs(np.mean(np.exp(1j * ph[:, j]))) < 0.02 and abs(np.mean(np.exp(2j * ph[:, j]))) < 0.02
    # two targets' phases are not locked to one another
    assert abs(np.mean(np.exp(1j * (ph[:, 0] - ph[:, 1])))) < 0.05
    # a longer run carries the same sequence on: what 256 sets gave stays the first 256
    assert np.array_equal(phase_sets(5, 2, 4 * PHASE_DRAWS)[:PHASE_DRAWS], ph)


def test_the_sampling_error_is_the_spread_of_the_blocks():
    rng = np.random.default_rng(0)
    v = (rng.uniform(size=4096) < 0.36).astype(float)
    assert block_se(v) == pytest.approx(math.sqrt(0.36 * 0.64 / 4096), rel=0.5)        # 16 blocks: an estimate good to a third
    assert block_se(np.full(256, 0.7)) == 0.0 and block_se(np.ones(1)) == 0.0


def test_the_series_is_only_summed_where_the_answer_is_not_0_or_1():
    import fmcw_radar.processing.cfarstats as cs
    from fmcw_radar.processing.detection import ncx2_sf as real_sf

    # 1e-10: the SciPy the phone runs returns -7.6e-12 for a survival function that is 0 (its 1 - cdf), the shortcut 0
    rng = np.random.default_rng(3)
    for nc in (0.5, 40.0, 3e4, 1e7):
        x = nc * rng.uniform(0.2, 1.8, 4000) + rng.uniform(0.0, 60.0, 4000)
        assert np.max(np.abs(cs._ncx2_sf_where_open(x, 2, np.full(4000, nc)) - real_sf(x, 2, nc))) < 1e-10
    assert np.max(np.abs(cs._ncx2_sf_where_open(x, 8, np.full(4000, nc)) - real_sf(x, 8, nc))) < 1e-10
    sizes = []
    real = cs._ncx2_sf
    try:
        cs._ncx2_sf = lambda x, df, nc: (sizes.append(np.size(x)), real(x, df, nc))[1]
        cs._ncx2_sf_where_open(3e4 * rng.uniform(0.2, 1.8, 4000), 2, np.full(4000, 3e4))
    finally:
        cs._ncx2_sf = real
    assert 0 < sum(sizes) < 1000                                               # 45 dB of SNR: one point in eight is open


def test_a_target_alone_reads_the_reports_own_cfar_figures(base):
    st = run_statistical(base)
    c = st.targets[0]["cfar"]
    # its cell's SNR is the one the report's CFAR node runs on: the grid, the walk and the local LO noise included
    assert c["snr_db"] == pytest.approx(st.extras["snr_cell_local_db"], abs=1e-6)
    stats = cfar_statistics(base)
    from fmcw_radar.processing.cfarstats import cfar_snr_for_pd

    # the same closed form with the leak of a target where it really reads instead of one standing on a cell
    assert c["snr_pd90_alone_db"] == pytest.approx(cfar_snr_for_pd(0.9, stats), abs=0.1)
    assert c["training_own_dbc"] == pytest.approx(10.0 * math.log10(stats["tone_leak"]), abs=0.5)
    assert c["scene_loss_db"] == 0.0 and c["scene_loss_geometric_db"] == 0.0 and c["threshold_rise_db"] == 0.0
    assert c["pd_scene"] == c["pd_alone"] == c["pd_scene_geometric"] and c["phase_draws"] == 1
    assert c["cell_others_dbc"] is None and c["training_others_dbc"] is None


def test_a_target_far_from_the_others_is_not_touched_by_them(base):
    far = apply_overrides(base, {"extra_targets": [{"kind": "human", "range_m": 8.0, "velocity_mps": -3.0}]})
    for t in run_statistical(far).targets:
        c = t["cfar"]
        assert abs(c["scene_loss_db"]) < 0.01 and abs(c["scene_loss_geometric_db"]) < 0.01 and c["threshold_rise_db"] < 0.05
        assert c["phase_draws"] == PHASE_DRAWS and c["pd_scene_se"] < 1e-6 and c["pd90_near_ceiling"] is False


def test_many_comparable_interferers_take_more_phase_sets_and_the_row_says_what_error_is_left(base):
    # jcas60's fan 20 dB above its target (fmcw_radar#58): 64 points, a ceiling of 0.359, and 256 sets said 0.414
    rng = np.random.default_rng(3)
    extra = [{"kind": "custom", "range_m": round(5.0 + float(rng.uniform(-4, 4)) * 0.0375, 6),
              "velocity_mps": round(2.0 + float(rng.uniform(-4, 4)), 6), "rcs_dbsm": -12.0} for _ in range(10)]
    scene, kept = scene_cfar(apply_overrides(base, {**PRIMARY_NOW, "extra_targets": extra}))
    r = scene.row(0)
    assert len(kept) == 11 and 0.3 < r["pd_scene_limit"] < 0.7 and r["snr_pd90_scene_db"] is None
    assert r["phase_draws"] == PHASE_DRAWS_MAX and 0.001 < r["pd_scene_limit_se"] < 0.02 and 0.001 < r["pd_scene_se"] < 0.02
    # the first 256 sets alone: an error above what the sequence is carried on for, and an honest one
    over = scene._over(scene._powers(0, phase_sets(scene.n_targets, 0, PHASE_DRAWS)))
    assert block_se(over) > PHASE_SE_TARGET and abs(float(np.mean(over)) - r["pd_scene_limit"]) < 4.0 * block_se(over)
    # and the map itself, counted
    mc = scene.monte_carlo(0, 600, seed=4)
    assert abs(mc["pd"] - r["pd_scene"]) < 3.5 * math.sqrt(r["pd_scene"] * (1.0 - r["pd_scene"]) / 600) + 2.0 * r["pd_scene_se"]


def test_the_wall_costs_several_db_and_how_many_depends_on_the_carrier_phases():
    scene, _ = scene_cfar(apply_overrides(load_config(ROW_A), {**PRIMARY, "extra_targets": WALL}))       # row A's own frame
    rows = [scene.row(i) for i in range(3)]
    a = rows[0]
    # the stronger image 1.3 cells away: its skirt in the training cells and its beating in the cell itself
    assert 3.0 < a["scene_loss_db"] < 8.0 and 0.5 < a["scene_loss_geometric_db"] < a["scene_loss_db"] - 1.0
    assert a["training_others_dbc"] > a["training_own_dbc"] + 5.0 and a["threshold_rise_db"] > 5.0
    assert a["snr_pd90_scene_db"] == pytest.approx(a["snr_pd90_alone_db"] + a["scene_loss_db"])
    # the strongest of the three loses least; the weakest, under both, is never detected at most phases
    assert rows[1]["scene_loss_db"] < a["scene_loss_db"]
    assert rows[2]["snr_pd90_scene_db"] is None and rows[2]["scene_loss_db"] is None and rows[2]["pd_scene_limit"] < 0.9
    assert rows[2]["pd_scene"] <= rows[2]["pd_scene_limit"] + 0.02 and rows[2]["pd_alone"] > 0.999
    json.dumps(rows, allow_nan=False)                                       # "never" is null, not Infinity


def test_a_ceiling_barely_above_the_reference_is_marked_and_its_db_figure_carries_a_large_error():
    scene, _ = scene_cfar(apply_overrides(load_config(ROW_A), {**PRIMARY_NOW, "extra_targets": WALL_NOW}))
    a = scene.row(0)
    assert 0.9 < a["pd_scene_limit"] < 0.95 and a["pd90_near_ceiling"] is True
    assert a["scene_loss_db"] > 10.0 and a["snr_pd90_scene_se_db"] > 0.3          # dB of sampling error, where 6.4 mm moved it by 10
    assert scene.row(1)["pd90_near_ceiling"] is False and scene.row(1)["snr_pd90_scene_se_db"] < 0.1
    md = to_markdown(build(apply_overrides(load_config(ROW_A), {**PRIMARY_NOW, "extra_targets": WALL_NOW})))
    assert " †" in md and "read the ceiling, not the dB" in md and "| phase sets |" in md and " ± " in md


def test_a_shorter_frame_separates_the_three_less_and_puts_a_ceiling_on_the_target(wall):
    # the three differ by 0.02 m/s: a quarter of the frame resolves a quarter of it, and at some phases the image
    # cancels the target in its own cell -- no SNR lifts that
    _, scene = wall
    a = scene.row(0)
    assert 0.6 < a["pd_scene_limit"] < 0.9 and a["snr_pd90_scene_db"] is None and a["pd_scene_geometric_limit"] == 1.0
    assert a["scene_loss_geometric_db"] is not None and scene.pd(0, 40.0, "any") == pytest.approx(a["pd_scene_limit"], abs=0.02)


@pytest.mark.parametrize("snr_db, how, mc_kw", [(12.0, "alone", {"alone": True}), (12.0, "any", {}), (18.0, "any", {}),
                                               (30.0, "any", {}), (14.0, "geometric", {"phases": "geometric"})])
def test_the_closed_form_follows_a_monte_carlo_of_the_map_itself(wall, snr_db, how, mc_kw):
    _, scene = wall
    trials = 600
    closed = scene.pd(0, snr_db, how)
    mc = scene.monte_carlo(0, trials, seed=11, snr_db=snr_db, **mc_kw)
    assert mc["trials"] == trials and mc["snr_db"] == pytest.approx(snr_db)
    assert 0.3 < closed < 0.9                                               # a point where being wrong would show
    sigma = math.sqrt(closed * (1.0 - closed) / trials)
    assert abs(mc["pd"] - closed) < 3.5 * sigma + 0.01


def test_a_target_alone_is_detected_as_often_as_the_map_counts(base):
    """The figure the report's "Pd 0.9 needs" is read off, held to 8000 counted frames.  The first-order form
    (until 0.2.43) said 0.868 here; the map counts 0.895 +- 0.003 and the form with the field as its mean 0.899."""
    scene, _ = scene_cfar(base)
    closed = scene.pd(0, 12.2, "alone")
    hits = sum(scene.monte_carlo(0, 1000, seed=seed, snr_db=12.2, alone=True)["detections"] for seed in range(40, 48))
    counted = hits / 8000.0
    sigma = math.sqrt(counted * (1.0 - counted) / 8000.0)
    assert closed == pytest.approx(0.899, abs=0.002) and abs(counted - closed) < 2.5 * sigma < 0.01


def test_a_field_that_is_not_this_maps_is_refused(base, monkeypatch):
    # the detection probability is taken in the directions the map's noise has on the CFAR's cells.  Statistics of a
    # padded Hann map know 162 of them; the response of an unwindowed map has 1.3e-3 of its power elsewhere, which
    # would be dropped without a word.  (The guard is coarse: Hann against Blackman is 1e-5 and passes.)
    import fmcw_radar.processing.scenecfar as sc

    rect = apply_overrides(base, {"processing.window_range": "rect", "processing.window_doppler": "rect"})
    real = sc.cfar_form
    monkeypatch.setattr(sc, "cfar_form", lambda cfg: real(base))
    with pytest.raises(ValueError, match="outside"):
        scene_cfar(rect)
    monkeypatch.setattr(sc, "cfar_form", real)
    for cfg in (base, rect):
        scene, _ = scene_cfar(cfg)
        assert scene.form.outside(scene._field(0)[0][0]) < 1e-5


def test_the_search_for_pd_090_stays_near_the_answer(wall, monkeypatch):
    # SciPy 1.8.1 (the phone's) takes sqrt(SNR) long over a non-central chi-square: a probe at 120 dB above the
    # target cost 20 s a row there and ran the phone-versions CI job out of its 40 minutes
    _, scene = wall
    asked = []
    real = scene.form.pd
    monkeypatch.setattr(scene.form, "pd", lambda coords: (asked.append(float(np.max(coords[..., 0]))), real(coords))[1])
    rows = [scene.row(i) for i in range(3)]
    assert len(asked) > 40 and 10.0 * math.log10(max(asked)) < max(r["snr_db"] for r in rows) + 8.0     # the row's own SNR, not a far end
    assert rows[2]["snr_pd90_scene_db"] is None and rows[1]["snr_pd90_scene_db"] is not None


def test_a_weak_point_under_a_strong_neighbours_skirt_is_never_over_its_threshold(base):
    # example 05's pair: a -20 dBsm point 12 cm (3 cells) from a car -- outside the car's main lobe, so the skirt
    # column says "not masked"; the car's sidelobes fill the point's training cells all the same
    cfg = apply_overrides(base, {"target.kind": "car", "target.range_m": 5.3,
                                 "extra_targets": [{"kind": "custom", "range_m": 5.42, "velocity_mps": 2.0, "rcs_dbsm": -20.0}]})
    st = run_statistical(cfg)
    car, point = st.targets
    assert point["masked"] is False and point["cfar"]["pd_alone"] > 0.999
    assert point["cfar"]["threshold_rise_db"] > 15.0 and point["cfar"]["snr_pd90_scene_db"] is None
    assert point["cfar"]["pd_scene_limit"] == 0.0 and point["cfar"]["pd_scene"] < 1e-6
    assert abs(car["cfar"]["scene_loss_db"]) < 0.05                          # and the car does not notice the point
    scene, kept = scene_cfar(cfg)
    assert scene.monte_carlo(1, 60, seed=3)["detections"] == 0
    assert scene.monte_carlo(1, 60, seed=3, alone=True)["detections"] == 60


def test_the_time_engines_frame_holds_the_field_the_closed_form_sums(wall):
    cfg, scene = wall
    tm = run_time(cfg)
    power = 10.0 ** (tm.rd_db / 10.0)
    h0, h1 = scene.mask.shape[0] // 2, scene.mask.shape[1] // 2
    zero = np.zeros((1, scene.n_targets))
    ref = None
    for i in range(scene.n_targets):
        c = scene.cells[i]
        patch = power[np.ix_((c[0] + np.arange(-h0, h0 + 1)) % power.shape[0], (c[1] + np.arange(-h1, h1 + 1)) % power.shape[1])]
        cell, train = scene._powers(i, zero)[:, :2].T                       # the table's own phases: what the time engine's delays give
        level = scene.level_db[i] - scene.level_db[0]
        cut_db = 10.0 * math.log10(patch[h0, h1])
        ref = cut_db - (10.0 * math.log10(cell[0]) + level) if ref is None else ref
        assert cut_db - ref == pytest.approx(10.0 * math.log10(cell[0]) + level, abs=0.3)
        assert 10.0 * math.log10(patch[scene.mask].mean() / patch[h0, h1]) == pytest.approx(10.0 * math.log10(train[0] / cell[0]), abs=0.3)
        # at this SNR the noise decides nothing: over the threshold or not is the field's own doing, in both
        assert bool(patch[h0, h1] > scene.alpha * patch[scene.mask].mean()) == bool(cell[0] > scene.alpha * train[0])


def test_what_is_not_on_one_look_or_not_on_the_map_carries_no_figures(base):
    mimo = run_statistical(load_config(REPO / "configs" / "radar_60g_mimo.yaml"))
    assert all(t["cfar"] is None for t in mimo.targets) and scene_cfar(load_config(REPO / "configs" / "radar_60g_mimo.yaml")) == (None, [])
    # a target beyond the IF band is filtered out before the ADC: no figures for it, and it is not in the others' cells
    beyond = base.max_range_m * 1.2
    cfg = apply_overrides(base, {"extra_targets": [{"kind": "car", "range_m": beyond, "velocity_mps": 2.0}]})
    rows = run_statistical(cfg).targets
    assert rows[1]["in_if_band"] is False and rows[1]["cfar"] is None
    alone = run_statistical(base).targets[0]["cfar"]
    assert rows[0]["cfar"]["phase_draws"] == 1 and rows[0]["cfar"]["snr_pd90_scene_db"] == pytest.approx(alone["snr_pd90_scene_db"], abs=1e-9)


def test_the_report_carries_the_table_and_says_what_the_skirt_column_is(base):
    rep = build(apply_overrides(base, {**PRIMARY, "extra_targets": WALL}))
    json.dumps(rep["targets"], allow_nan=False)
    assert all(set(t["cfar"]) >= {"snr_db", "pd_scene", "pd_scene_geometric", "snr_pd90_scene_db", "scene_loss_db", "threshold_rise_db",
                                  "pd_scene_se", "pd_scene_limit_se", "snr_pd90_scene_se_db", "pd90_near_ceiling", "phase_draws"}
               for t in rep["targets"])
    md = to_markdown(rep)
    assert "### The map's CA-CFAR with the whole table on it" in md and "| never |" in md
    assert "an envelope" in md and "not a detection verdict" in md and "†" not in md              # the old table: a ceiling of 1
    assert "The map's CA-CFAR with the whole table" not in to_markdown(build(base))      # one target: the CFAR node already says it


SECOND = [{"kind": "human", "range_m": 9.9, "velocity_mps": -1.0}, {"kind": "custom", "range_m": 5.42, "velocity_mps": 2.0, "rcs_dbsm": -20.0}]


@pytest.mark.parametrize("config, overrides", [
    ("radar_60g_subarray_g36_x10lo.yaml", {**PRIMARY_NOW, "extra_targets": WALL_NOW}),      # jcas60's wall: a noise file, 0.87 a pattern
    ("radar_60g_sensing.yaml", {"extra_targets": SECOND, "chirp.n_chirps": 32}),            # the loop's own noise, 0.47
    ("radar_60g_sensing_leakage.yaml", {"extra_targets": SECOND, "chirp.n_chirps": 32}),    # the leakage compresses the receiver
])
def test_asked_on_its_own_it_is_the_reports_table(config, overrides):
    """``scene_cfar(cfg)`` with nothing handed in is what the report puts in
    ``targets[].cfar``, value for value (fmcw_radar#76): one LO spectrum
    (``frame_lo``'s varying part) and one receiver (the leakage's
    compression).  Until 0.2.49 it built the whole LO's and an uncompressed
    receiver -- 0.21 dB of SNR on the second table here, 0.65 dB on the
    third -- so a caller counting frames at its SNR was not counting at the
    report's."""
    cfg = load_config(REPO / "configs" / config, overrides)
    st = run_statistical(cfg)
    scene, kept = scene_cfar(cfg)
    assert st.extras["pattern"]["share"] > 0.4 and len(kept) == len(cfg.targets)
    for k, i in enumerate(kept):
        assert scene.row(k) == st.targets[i]["cfar"]
    # and the whole LO, handed in, is not the same table: the test would pass on nothing if the two were equal anyway
    whole, _ = scene_cfar(cfg, RangeCorrelation.from_config(cfg))
    assert max(abs(whole.row(k)["snr_db"] - scene.row(k)["snr_db"]) for k in range(len(kept))) > 5e-4


def test_the_uncompressed_receiver_is_still_there_to_ask_for():
    cfg = load_config(REPO / "configs" / "radar_60g_sensing_leakage.yaml", {"extra_targets": SECOND, "chirp.n_chirps": 32})
    squeeze = leakage_squeeze(cfg)
    assert squeeze[0] < squeeze[1] < 0.0 and leakage_squeeze(load_config(REPO / "configs" / "radar_60g_sensing.yaml")) == (0.0, 0.0)
    scene, _ = scene_cfar(cfg)
    bare, _ = scene_cfar(cfg, squeeze=(0.0, 0.0))
    # every echo loses the signal's compression, the thermal noise less and the ADC's quantisation noise nothing:
    # the cell's SNR falls by what the budget's does, more than the two compressions' difference
    fall = link_budget(cfg).snr_cell_db - with_compression(link_budget(cfg), *squeeze).snr_cell_db
    assert fall > squeeze[1] - squeeze[0] > 0.3
    assert bare.row(0)["snr_db"] - scene.row(0)["snr_db"] == pytest.approx(fall, abs=0.01)
