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
from fmcw_radar.engine.statistical import scene_cfar
from fmcw_radar.engine.timedomain import run_time
from fmcw_radar.processing.cfarstats import cfar_pd, cfar_pd_steady, cfar_statistics, cfar_statistics_2d
from fmcw_radar.processing.scenecfar import PHASE_DRAWS, phase_sets
from fmcw_radar.processing.windows import window
from fmcw_radar.report import build, to_markdown

REPO = Path(__file__).resolve().parent.parent
ROW_A = REPO / "configs" / "radar_60g_subarray_g36_x10lo.yaml"
# a target with a wall 0.5 m beside the line of sight: the path over the wall on one leg is 3 dB stronger and 1.3
# range cells further, the path over it on both legs weaker and 2.6 cells further (jcas60's scene, fmcw_radar#58)
WALL = [{"kind": "custom", "range_m": 5.055749, "velocity_mps": 1.980581, "rcs_dbsm": -6.703633},
        {"kind": "custom", "range_m": 5.105197, "velocity_mps": 1.961161, "rcs_dbsm": -15.472002}]
PRIMARY = {"target.kind": "custom", "target.range_m": 5.0063, "target.velocity_mps": 2.0, "target.rcs_dbsm": -9.978125}


@pytest.fixture(scope="module")
def base():
    return apply_overrides(load_config(ROW_A), {"chirp.n_chirps": 16})       # a short frame: the Monte Carlo's maps are a quarter the size


@pytest.fixture(scope="module")
def wall(base):
    cfg = apply_overrides(base, {**PRIMARY, "extra_targets": WALL})
    scene, kept = scene_cfar(cfg)
    assert kept == [0, 1, 2]
    return cfg, scene


def test_cfar_pd_steady_is_cfar_pd_when_the_training_cells_hold_the_targets_own_leak():
    for looks in (1, 4):
        st = cfar_statistics_2d(window("hann", 32), 1, window("hann", 128), 4, 2, 8, 1e-4, looks)
        snr_db = np.array([-5.0, 6.0, 11.0, 14.0, 25.0])
        s = looks * 10.0 ** (snr_db / 10.0)
        assert cfar_pd_steady(s, st["tone_leak"] * s, st) == pytest.approx(cfar_pd(snr_db, st), abs=1e-12)
    # more in the training cells: a lower probability; more in the cell: a higher one
    st = cfar_statistics_2d(window("hann", 32), 1, window("hann", 128), 4, 2, 8, 1e-4)
    assert cfar_pd_steady(20.0, 1.0, st)[0] < cfar_pd_steady(20.0, 0.2, st)[0] < cfar_pd_steady(40.0, 0.2, st)[0]


def test_the_phase_sets_keep_the_target_at_zero_and_fill_the_circle():
    ph = phase_sets(5, 2)
    assert ph.shape == (PHASE_DRAWS, 5) and np.all(ph[:, 2] == 0.0)
    for j in (0, 1, 3, 4):
        assert abs(np.mean(np.exp(1j * ph[:, j]))) < 0.02 and abs(np.mean(np.exp(2j * ph[:, j]))) < 0.02
    # two targets' phases are not locked to one another
    assert abs(np.mean(np.exp(1j * (ph[:, 0] - ph[:, 1])))) < 0.05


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


def test_the_search_for_pd_090_stays_near_the_answer(wall, monkeypatch):
    # SciPy 1.8.1 (the phone's) takes sqrt(SNR) long over a non-central chi-square: a probe at 120 dB above the
    # target cost 20 s a row there and ran the phone-versions CI job out of its 40 minutes
    import fmcw_radar.processing.scenecfar as sc

    _, scene = wall
    asked = []
    real = sc.cfar_pd_steady
    monkeypatch.setattr(sc, "cfar_pd_steady", lambda cell, training, stats: (asked.append(float(np.max(cell))), real(cell, training, stats))[1])
    rows = [scene.row(i) for i in range(3)]
    assert len(asked) > 100 and 10.0 * math.log10(max(asked)) < max(r["snr_db"] for r in rows) + 8.0     # the row's own SNR, not a far end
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
        cell, train = scene._powers(i, zero)                                # the table's own phases: what the time engine's delays give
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
    assert all(set(t["cfar"]) >= {"snr_db", "pd_scene", "pd_scene_geometric", "snr_pd90_scene_db", "scene_loss_db", "threshold_rise_db"}
               for t in rep["targets"])
    md = to_markdown(rep)
    assert "### The map's CA-CFAR with the whole table on it" in md and "| never |" in md
    assert "an envelope" in md and "not a detection verdict" in md
    assert "The map's CA-CFAR with the whole table" not in to_markdown(build(base))      # one target: the CFAR node already says it
