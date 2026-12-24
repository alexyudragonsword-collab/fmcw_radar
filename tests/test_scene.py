"""A target table from outside the config (``--targets``), where a fast
target reads on the map, and the masking table's two rules that a scene of
several scatterers leans on: Doppler offsets are offsets on the map, and
the LO noise near a tone is the beat sideband with every order in
(fmcw_radar#55)."""

import dataclasses
import hashlib
import importlib.util
import json
import math
from pathlib import Path

import numpy as np
import pytest

from fmcw_radar.config import apply_overrides, load_config
from fmcw_radar.engine import run_statistical
from fmcw_radar.engine.statistical import beat_sideband
from fmcw_radar.engine.timedomain import beat_frame, run_time
from fmcw_radar.lo import LOProfile
from fmcw_radar.phase_noise import RangeCorrelation
from fmcw_radar.processing.moving import MovingTarget
from fmcw_radar.processing.rd import range_fft
from fmcw_radar.processing.windows import coherent_gain_db, enbw_bins, range_window, window
from fmcw_radar.report import build, report, to_markdown
from fmcw_radar.scene import load_scene

REPO = Path(__file__).resolve().parent.parent
ROW_A = REPO / "configs" / "radar_60g_subarray_g36_x10lo.yaml"

SCENE = """\
# a person as two scatterers, a ghost behind the wall, a blade tip beyond the unambiguous velocity
target: {kind: human, range_m: 4.0, velocity_mps: 1.2}
extra_targets:
  - {kind: custom, range_m: 4.15, velocity_mps: 2.8, rcs_dbsm: -12.0}
  - {kind: custom, range_m: 7.3, velocity_mps: -1.2, rcs_dbsm: -20.0}
  - {kind: custom, range_m: 2.5, velocity_mps: 30.0, rcs_dbsm: -25.0}
"""


def _tool():
    spec = importlib.util.spec_from_file_location("budget_report_tool", REPO / "tools" / "budget_report.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _car(base, range_m, velocity_mps, **more):
    return apply_overrides(base, {"extra_targets": [{"kind": "car", "range_m": range_m, "velocity_mps": velocity_mps}], **more})


# ------------------------------------------------------------------ the scene file
def test_the_tool_takes_its_targets_from_a_scene_file_and_the_report_says_so(tmp_path, capsys):
    scene = tmp_path / "person_and_ghost.yaml"
    scene.write_text(SCENE, encoding="utf-8")
    out = tmp_path / "with.json"
    assert _tool().main([str(ROW_A), "--targets", str(scene), "--json", str(out)]) == 0
    md = capsys.readouterr().out
    rep = json.loads(out.read_text(encoding="utf-8"))
    # the report names the file (no directory: it must not depend on where it was run) and the hash of its bytes
    assert rep["scene"] == {"source": "file", "file": "person_and_ghost.yaml", "n_targets": 4,
                            "sha256": hashlib.sha256(scene.read_bytes()).hexdigest()}
    assert "person_and_ghost.yaml" in md and rep["scene"]["sha256"] in md and str(tmp_path) not in md
    # its targets are the file's, all of them, in the file's order
    assert [(t["kind"], t["range_m"], t["velocity_mps"]) for t in rep["targets"]] == [
        ("human", 4.0, 1.2), ("custom", 4.15, 2.8), ("custom", 7.3, -1.2), ("custom", 2.5, 30.0)]
    assert rep["target"]["range_m"] == 4.0 and rep["target"]["velocity_mps"] == 1.2
    # ... and everything else is what a config holding those targets reports, key by key
    same = apply_overrides(load_config(ROW_A), {
        "target.range_m": 4.0, "target.velocity_mps": 1.2,
        "extra_targets": [{"kind": "custom", "range_m": 4.15, "velocity_mps": 2.8, "rcs_dbsm": -12.0},
                          {"kind": "custom", "range_m": 7.3, "velocity_mps": -1.2, "rcs_dbsm": -20.0},
                          {"kind": "custom", "range_m": 2.5, "velocity_mps": 30.0, "rcs_dbsm": -25.0}]})
    ref = json.loads(json.dumps(_tool()._plain(build(same)), sort_keys=True))
    assert ref.pop("scene") == {"source": "config", "n_targets": 4}
    got = dict(rep)
    got.pop("scene")
    assert got == ref
    # without the option the targets are the config's own, and the report says that too
    plain = tmp_path / "without.json"
    assert _tool().main([str(ROW_A), "--json", str(plain)]) == 0
    own = json.loads(plain.read_text(encoding="utf-8"))
    assert own["scene"] == {"source": "config", "n_targets": 1} and own["target"]["range_m"] == load_config(ROW_A).target.range_m
    assert "Targets: from" not in capsys.readouterr().out


def test_a_scene_replaces_the_targets_whole_and_nothing_else(tmp_path):
    base = apply_overrides(load_config(ROW_A), {"target.angle_deg": 20.0, "target.rcs_dbsm": 3.0,
                                                "extra_targets": [{"kind": "car", "range_m": 9.0}]})
    p = tmp_path / "s.yaml"
    p.write_text("target: {kind: human, range_m: 4.0}\n", encoding="utf-8")
    cfg = load_scene(p).apply(base)
    # a field the scene leaves out is the class's default, not the replaced target's; the config's extras are gone
    assert cfg.target.angle_deg == 0.0 and cfg.target.rcs_dbsm is None and cfg.extra_targets == ()
    assert cfg.target.velocity_mps == type(cfg.target)().velocity_mps
    import dataclasses
    assert dataclasses.replace(cfg, target=base.target, extra_targets=base.extra_targets) == base
    # a kind without an RCS reads the sourced value, as in a config; one written down is the scene's own
    rows = build(base, load_scene(p))["targets"]
    assert rows[0]["rcs_source"] != "config"
    p.write_text("target: {kind: human, range_m: 4.0, rcs_dbsm: -7.5}\n", encoding="utf-8")
    assert build(base, load_scene(p))["targets"][0]["rcs_source"] == "config"
    # the report never names a file its numbers did not come from
    with pytest.raises(ValueError, match="not the scene's"):
        report(base, run_statistical(base), load_scene(p))


@pytest.mark.parametrize("text, exc, says", [
    ("- {kind: human, range_m: 4.0}\n", TypeError, "'target'"),                       # a bare list: which one is the primary?
    ("extra_targets:\n  - {kind: human, range_m: 4.0}\n", KeyError, "needs 'target'"),
    ("target: {kind: human}\nchirp: {n_chirps: 128}\n", KeyError, "'chirp'"),         # a scene is targets and nothing else
    ("target: {kind: human, speed: 3}\n", KeyError, "'speed'"),
    ("target: {kind: fan, range_m: 2.0}\n", ValueError, "target.kind"),
    ("target: {kind: human}\nextra_targets: {kind: car}\n", TypeError, "list"),
    ("target: {kind: human}\nextra_targets:\n  - {kind: car, range_m: far}\n", ValueError, "extra_targets[0]"),
])
def test_a_scene_file_that_cannot_be_placed_is_refused_by_name(tmp_path, text, exc, says):
    p = tmp_path / "bad_scene.yaml"
    p.write_text(text, encoding="utf-8")
    with pytest.raises(exc) as err:
        load_scene(p)
    assert says in str(err.value)


# ------------------------------------------------------------------ where a fast target reads
def test_a_velocity_beyond_the_band_reads_folded_and_the_report_flags_it():
    base = load_config(ROW_A)
    vmax = base.max_velocity_mps
    assert vmax == pytest.approx(12.4914, abs=1e-4)
    for v, folds in ((2.0, 0), (-12.0, 0), (14.0, 1), (30.0, 1), (40.0, 2), (-14.0, -1), (-40.0, -2)):
        v_map, n = base.velocity_on_map(v)
        assert n == folds and v_map == pytest.approx(v - folds * 2.0 * vmax, abs=1e-12) and -vmax <= v_map < vmax
    assert base.velocity_on_map(vmax) == (pytest.approx(-vmax), 1)          # the band is [-max, +max): the edge reads negative
    fast = apply_overrides(base, {"target.velocity_mps": 30.0})
    rep = build(fast)
    T = rep["target"]
    # the Doppler the report states is the physical one, unfolded; where it reads is beside it, with the fold count
    assert T["doppler_hz"] == pytest.approx(2.0 * 30.0 / fast.band.wavelength_m, rel=1e-12)
    assert T["doppler_folds"] == 1 and T["velocity_map_mps"] == pytest.approx(30.0 - 2.0 * vmax)
    assert T["range_walk_m"] == pytest.approx(30.0 * 64 * fast.chirp.pri_s) and T["range_walk_cells"] == pytest.approx(5.12, abs=0.01)
    row = rep["targets"][0]
    assert (row["velocity_map_mps"], row["doppler_folds"], row["range_walk_m"]) == (T["velocity_map_mps"], 1, T["range_walk_m"])
    md = to_markdown(rep)
    assert "beyond the unambiguous velocity" in md and "+5.02 m/s" in md and "5.1 range cells" in md
    slow = to_markdown(build(base))
    assert "beyond the unambiguous velocity" not in slow and "range cells of c/2B" not in slow
    # the time engine puts the peak there: within one velocity cell of the folded reading, 25 m/s from the true one
    tm = run_time(fast, noise=False, quantise=False)
    assert abs(tm.peak_velocity_mps - T["velocity_map_mps"]) < fast.velocity_resolution_mps
    assert abs(tm.peak_velocity_mps - 30.0) > 20.0


# ------------------------------------------------------------------ the masking table
def test_masking_reads_the_doppler_offset_on_the_map_however_many_folds():
    """A car one range bin from the human and at its velocity masks it, and
    so does a car one, two or three unambiguous bands faster that reads at
    the same place.  (Until 0.2.40 the table folded once: two bands apart
    read 51 Doppler bins apart and the margin as +83 dB.)  A faster car
    does not read where a slower one at the same range does -- the Doppler
    is part of the beat, ``v f0 / S`` of range -- so each is put where its
    peak lands on the slow one's; the frame is 4 chirps, short enough that
    none of them walks through a cell (tests/test_moving.py has the walk)."""
    base = apply_overrides(load_config(ROW_A), {"chirp.n_chirps": 4})
    span = 2.0 * base.max_velocity_mps
    place = MovingTarget(base, 5.05, 2.0).peak()["range_map_m"]
    ref = run_statistical(_car(base, 5.05, 2.0)).targets[0]
    assert ref["masked"] and ref["interference_kind"] == "window" and ref["margin_db"] < -10.0
    for k in (-3, -2, -1, 1, 2, 3):
        v = 2.0 + k * span
        r_car = 5.05 - (MovingTarget(base, 5.05, v).peak()["range_map_m"] - place)
        car = MovingTarget(base, r_car, v).peak()
        assert car["range_map_m"] == pytest.approx(place, abs=1e-4) and abs(r_car - 5.05) > 0.02       # it had to be moved
        row = run_statistical(_car(base, r_car, v)).targets[0]
        assert row["masked"] and row["margin_db"] == pytest.approx(ref["margin_db"], abs=1.0), k
    # half a band away it is as far as it gets, and clear
    far = run_statistical(_car(base, 5.05, 2.0 + 0.5 * span)).targets[0]
    assert not far["masked"] and far["margin_db"] > 5.0               # 4 chirps: two Doppler bins is all the band has


def test_two_targets_in_one_range_bin_are_separated_by_doppler():
    """A car in the human's range bin at another velocity does not mask it:
    15 Doppler bins away the car's Hann skirt and its LO noise are both far
    under the human.  Until 0.2.40 the LO-noise term inside one range bin
    was written as 0 dBc -- the car's full level -- whatever the velocity."""
    base = load_config(ROW_A)
    for r_car in (5.0, 5.02, 5.036, 5.04):
        row = run_statistical(_car(base, r_car, 8.0)).targets[0]
        assert not row["masked"] and row["margin_db"] > 40.0, r_car
    # the margin does not jump where the range offset crosses one bin
    m = [run_statistical(_car(base, r, 8.0)).targets[0]["margin_db"] for r in (5.036, 5.037, 5.038, 5.039)]
    assert max(m) - min(m) < 2.0
    # the same velocity in the same bin is the car's own cell: masked by the whole 20 dB between the two
    same = run_statistical(_car(base, 5.0, 2.0)).targets
    assert same[0]["masked"] and same[0]["margin_db"] == pytest.approx(same[0]["ps_adc_dbm"] - same[1]["ps_adc_dbm"], abs=0.05)
    # the time engine: the human's cell stands far over the rest of that range column
    tm = run_time(_car(base, 5.0, 8.0))
    j = int(np.argmin(np.abs(tm.range_axis_m - 5.0)))
    col = tm.rd_db[:, j]
    i_h = int(np.argmin(np.abs(tm.velocity_axis_mps - 2.0)))
    assert col[i_h] - float(np.median(col)) > 30.0


def test_the_lo_noise_near_a_tone_is_the_sideband_with_every_order_in():
    """Within a few range bins of a tone -- and in its own bin -- the first
    order of the residual falls as f^2 while the in-band noise beating with
    itself stays.  The time engine's frame with the LO's noise minus the
    one without, range-transformed chirp by chirp, shows it; the masking
    table's phase-noise term is that level, not the first order's."""
    base = apply_overrides(load_config(ROW_A), {"target.kind": "car", "target.velocity_mps": 0.0})
    n = base.n_samples
    df = base.rx.adc_fs_hz / n
    enbw = enbw_bins(range_window(base.processing.window_range, n, base.n_blank)) * df
    rc = RangeCorrelation(LOProfile.from_config(base), base.tau_s())
    sb = beat_sideband(base, rc)
    kw = dict(noise=False, quantise=False, compress=False, hpf=False, leakage=False, seed=1, n_chirps=64)
    with_pn, _ = beat_frame(base, None, phase_noise=True, rc=rc, **kw)
    without, _ = beat_frame(base, None, phase_noise=False, **kw)
    spec = range_fft(with_pn - without, base.processing.window_range, 1, base.n_blank)
    var = np.mean(np.abs(spec - spec.mean(axis=0)) ** 2, axis=0)          # chirp to chirp: the carrier's loss is the mean
    tone = float(np.max(np.abs(range_fft(without, base.processing.window_range, 16, base.n_blank)) ** 2))
    pk = int(np.argmax(np.abs(range_fft(without, base.processing.window_range, 1, base.n_blank)[0])))
    for k in (0, 1, 2, 3):
        time = 10.0 * math.log10(var[pk + k] / tone)
        assert abs(time - float(sb.sidelobe_dbc(k * df, enbw))) < 2.0, k
        if k:
            assert time - float(rc.sidelobe_dbc(k * df, enbw)) > 6.0, k     # 17.8 / 12.4 / 8.6 dB over the first order
    # the table: a weak target two range bins from the car, half the Doppler band away -- the car's LO noise is what reaches it
    cell_off = -coherent_gain_db(window(base.processing.window_doppler, base.chirp.n_chirps))
    # (placed so that it reads two bins out: at that velocity its peak is 6 cm past where it stands)
    v_weak = base.max_velocity_mps
    shift = MovingTarget(base, 5.0, v_weak).peak()["range_map_m"] - 5.0
    two = apply_overrides(base, {"extra_targets": [{"kind": "custom", "range_m": base.target.range_m + 0.075 - shift,
                                                    "velocity_mps": v_weak, "rcs_dbsm": -40.0}]})
    st2 = run_statistical(two)
    car, weak = st2.targets
    assert weak["interference_kind"] == "phase noise" and weak["hpf_db"] == car["hpf_db"] == 0.0
    # the car's skirt there, rel. the car; the weak target's own peak is its level less what its walk costs (0.2.41)
    at_weak = weak["interference_dbc"] + weak["ps_adc_dbm"] - weak["range_walk_loss_db"] - car["ps_adc_dbm"]
    d_beat = (weak["range_map_m"] - car["range_map_m"]) * 2.0 * base.slope_hz_per_s / 299_792_458.0       # where the two read
    # half the Doppler band from the car, the weak target sees what of the car's LO noise differs chirp to chirp
    # (0.2.47): under this LO -- a noise file, the chirp generator's TDC undithered -- 0.87 of the quantisation
    # repeats and stays in the car's own row.  What is left is the noise beating with itself *and with that
    # pattern*: 6.2 dB under the whole LO's sideband, where the noise alone would be 15.5 dB under it (the time
    # engine's frame reads -79.0 dBc per bin two bins out; with the pattern -78.1, the noise alone -87.5)
    share = st2.extras["pattern"]["share"]
    assert share == pytest.approx(0.87, abs=0.04) and not st2.extras["pattern"]["noise"]
    vary = LOProfile.from_config(base).varying(share)
    sb_v = beat_sideband(base, RangeCorrelation(vary, base.tau_s()))
    assert at_weak == pytest.approx(float(sb_v.sidelobe_dbc(d_beat, enbw)) + cell_off, abs=1e-6)
    whole = float(sb.sidelobe_dbc(d_beat, enbw)) + cell_off
    alone = float(beat_sideband(base, RangeCorrelation(dataclasses.replace(vary, pattern=None), base.tau_s())).sidelobe_dbc(d_beat, enbw)) + cell_off
    assert whole - 8.0 < at_weak < whole - 4.5 and at_weak - alone > 7.0
    assert at_weak - (float(rc.sidelobe_dbc(d_beat, enbw)) + cell_off) > 2.0                   # still over the whole LO's first order
