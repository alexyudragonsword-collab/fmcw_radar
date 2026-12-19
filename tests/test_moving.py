"""A target that moves during the frame (fmcw_radar#55, ROADMAP P1 #9 until
0.2.41): what walking through range cells costs its peak, where it reads,
and the skirt it lays on other targets -- each against the time engine,
whose delay is ``2 (R + v t) / c`` by construction."""

from pathlib import Path

import numpy as np
import pytest

from fmcw_radar.config import apply_overrides, load_config
from fmcw_radar.config.schema import C0
from fmcw_radar.engine import run_statistical
from fmcw_radar.engine.timedomain import run_time
from fmcw_radar.processing.moving import MovingTarget
from fmcw_radar.report import build, to_markdown

REPO = Path(__file__).resolve().parent.parent
ROW_A = REPO / "configs" / "radar_60g_subarray_g36_x10lo.yaml"


@pytest.fixture(scope="module")
def base():
    return load_config(ROW_A)


def test_a_standing_target_loses_nothing_and_the_loss_follows_the_cells_walked(base):
    still = MovingTarget(base, 5.0, 0.0).peak()
    st = run_statistical(apply_overrides(base, {"target.velocity_mps": 0.0}))
    assert still["walk_loss_db"] < 1e-3 and still["range_map_m"] == pytest.approx(5.0, abs=1e-4)
    # standing still, the grid's loss is the two scalloping terms and nothing else
    assert still["grid_loss_db"] == pytest.approx(st.extras["scalloping_range_db"] + st.extras["scalloping_doppler_db"], abs=1e-6)
    loss = {v: MovingTarget(base, 5.0, v).peak()["walk_loss_db"] for v in (2.0, 6.0, 12.0, 30.0, -30.0, 45.0)}
    assert loss[2.0] == pytest.approx(0.021, abs=0.005)                       # the default target: a third of a cell
    assert loss[30.0] == pytest.approx(3.73, abs=0.05) and loss[45.0] == pytest.approx(6.39, abs=0.05)
    assert loss[2.0] < loss[6.0] < loss[12.0] < loss[30.0] < loss[45.0]
    assert loss[-30.0] == pytest.approx(loss[30.0], abs=0.01)                 # approaching or receding: the same walk
    # it is the cells walked, not the speed: a quarter of the frame at 30 m/s walks 1.3 cells and loses what 7.5 m/s does in a whole one
    short = apply_overrides(base, {"chirp.n_chirps": 16})
    quarter = MovingTarget(short, 5.0, 30.0).peak()["walk_loss_db"]
    assert quarter == pytest.approx(MovingTarget(base, 5.0, 7.5).peak()["walk_loss_db"], abs=0.05) and quarter < 0.5
    # the search window held the peak every time
    assert not any(MovingTarget(base, 5.0, v).peak()["at_edge"] for v in (0.0, 30.0, -45.0, 90.0))


def test_the_peak_reads_at_the_mid_frame_range_plus_the_dopplers_share_of_the_beat(base):
    f_end = base.band.center_hz + 0.5 * base.band.sweep_hz
    frame = base.chirp.n_chirps * base.chirp.pri_s
    for v in (0.2, 2.0, 30.0, -30.0):
        # the Hann windows are DFT-even: their weight sits at N / 2 steps -- half the frame, half the chirp
        want = 5.0 + v * 0.5 * frame + v * f_end / base.slope_hz_per_s        # 30 m/s: 9.6 cm to mid-frame + 4.65 cm of Doppler
        pk = MovingTarget(base, 5.0, v).peak()
        assert pk["range_map_m"] == pytest.approx(want, abs=2e-4), v
        assert pk["doppler_map_hz"] == pytest.approx(2.0 * v * base.band.center_hz / C0, abs=0.05 / frame)
    assert MovingTarget(base, 5.0, 30.0).peak()["range_map_m"] - 5.0 == pytest.approx(0.1425, abs=0.0005)
    # a longer idle moves the frame's middle, one chirp has no frame to be in the middle of
    idle = apply_overrides(base, {"chirp.idle_s": 100e-6})
    assert MovingTarget(idle, 5.0, 2.0).peak()["range_map_m"] - 5.0 == pytest.approx(2.0 * (64 * 200e-6 / 2 + f_end / base.slope_hz_per_s), abs=2e-4)
    one = apply_overrides(base, {"chirp.n_chirps": 1})
    assert MovingTarget(one, 5.0, 2.0).peak()["range_map_m"] - 5.0 == pytest.approx(2.0 * f_end / base.slope_hz_per_s, abs=2e-4)


@pytest.mark.parametrize("v", [2.0, 14.0, 30.0, -30.0])
def test_the_expected_snr_follows_the_time_engine_at_any_velocity(base, v):
    """Invariant #3 for a target that walks: until 0.2.41 the expected SNR
    was a standing target's and the time engine read 1.02 / 3.71 dB under
    it at 14 / 30 m/s."""
    cfg = apply_overrides(base, {"target.velocity_mps": v})
    st = run_statistical(cfg)
    tm = run_time(cfg)
    assert tm.snr_cell_db - st.extras["snr_cell_expected_db"] == pytest.approx(0.0, abs=0.4)
    assert tm.peak_range_m == pytest.approx(st.extras["range_map_m"], abs=base.range_resolution_m / base.processing.range_pad)
    assert st.extras["snr_cell_on_grid_db"] == pytest.approx(st.snr_cell_db - st.extras["grid_loss_db"])
    assert st.extras["grid_loss_db"] >= st.extras["range_walk_loss_db"] - 1e-9
    row = st.targets[0]
    assert row["range_walk_loss_db"] == st.extras["range_walk_loss_db"] and row["range_map_m"] == st.extras["range_map_m"]
    assert row["snr_cell_moving_db"] == pytest.approx(row["snr_cell_db"] - row["range_walk_loss_db"])
    assert row["snr_cell_db"] == pytest.approx(st.snr_cell_db)                # the budget's own stays a standing target's


def _alone(cfg, t):
    c = apply_overrides(cfg, {"target.kind": t.kind, "target.range_m": t.range_m, "target.velocity_mps": t.velocity_mps,
                              "target.rcs_dbsm": t.rcs_dbsm, "extra_targets": []})
    return run_time(c, noise=False, phase_noise=False, quantise=False)


def _time_margin(cfg):
    """The human's peak (alone) over what the car (alone) puts in that cell and its neighbours half a bin either way."""
    human, car = _alone(cfg, cfg.targets[0]), _alone(cfg, cfg.targets[1])
    b, a = (int(x) for x in np.unravel_index(int(np.argmax(human.rd_db)), human.rd_db.shape))
    half = cfg.processing.range_pad // 2
    return float(human.rd_db[b, a] - car.rd_db[b, a - half:a + half + 1].max())


@pytest.mark.parametrize("r_car, k, masked, tol", [
    (5.05, 0, True, 1.5),             # at the human's velocity, one cell away: masked (table -15.75, time -16.47 dB)
    (5.05, -1, True, 1.5),            # one band slower: it walks 3.9 cells from 5.05 m back over the human (-10.85 / -10.15)
    (5.05, 1, False, 3.0),            # one band faster: it walks away and reads 13 cm farther (+43.60 / +41.79)
    (5.05, -2, False, 3.5),           # two bands slower: 8 cells of walk, a smear 24 dB under the human (+24.45 / +26.98)
])
def test_a_walking_interferers_skirt_is_what_the_time_engine_shows(base, r_car, k, masked, tol):
    """The table's window term is the interferer's own moving response at
    the victim's place.  In 0.2.40 it was a standing target's window at the
    folded Doppler offset: -15.30 dB (masked) for every one of these."""
    v = 2.0 + k * 2.0 * base.max_velocity_mps
    cfg = apply_overrides(base, {"extra_targets": [{"kind": "car", "range_m": r_car, "velocity_mps": v}]})
    row = run_statistical(cfg).targets[0]
    assert row["masked"] is masked and row["interference_kind"] == "window"
    assert row["margin_db"] == pytest.approx(_time_margin(cfg), abs=tol)


def test_the_report_states_the_walk_and_keeps_the_budget_a_standing_targets(base):
    slow, fast = build(base), build(apply_overrides(base, {"target.velocity_mps": 30.0}))
    for rep in (slow, fast):
        T, D = rep["target"], rep["detection"]
        assert D["range_walk_loss_db"] == T["range_walk_loss_db"] == rep["targets"][0]["range_walk_loss_db"]
        assert D["snr_cell_moving_db"] == pytest.approx(D["snr_cell_db"] - D["range_walk_loss_db"])
        assert D["pd_moving"] <= D["pd"] and T["range_map_m"] == rep["targets"][0]["range_map_m"]
    assert fast["detection"]["snr_cell_db"] == slow["detection"]["snr_cell_db"]           # the budget does not know the velocity
    assert fast["budget"] == slow["budget"]
    assert fast["detection"]["range_walk_loss_db"] == pytest.approx(3.73, abs=0.05) and slow["detection"]["range_walk_loss_db"] < 0.05
    md = to_markdown(fast)
    assert "3.73 dB under a standing target's" in md and "reads at 5.143 m" in md and "The budget below is the standing target's" in md
    assert "under a standing target's" not in to_markdown(slow)
    # a weak fast target: the walk is the difference between detected and not
    blade = build(apply_overrides(base, {"target.kind": "custom", "target.rcs_dbsm": -42.0, "target.velocity_mps": 45.0}))["detection"]
    assert blade["pd"] > 0.5 > blade["pd_moving"]
