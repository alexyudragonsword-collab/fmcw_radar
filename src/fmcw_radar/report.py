"""The radar's budget as a structured report: ``report`` (dict) and ``to_markdown``.

``tools/budget_report.py`` is the command line over these (d2d_link's
``report.py`` method).  Nothing here simulates beyond the statistical engine
(invariant #1: it reads the config and ``StatResult``); every number that
is not the config's own carries its source (invariant #5).
"""

from __future__ import annotations

from .config.schema import RadarConfig
from .engine.statistical import REPORT_OFFSETS_M, StatResult, hpf_map_shift_db, run_statistical
from .processing.detection import pd_swerling0
from .scene import Scene, config_scene
from .sources import all_entries


def report(cfg: RadarConfig, st: StatResult, scene: Scene | None = None) -> dict:
    """``scene``: the target table ``cfg``'s targets were taken from, when it
    was not the config's own (``build`` applies it); the report records it."""
    if scene is not None and (scene.target, scene.extra_targets) != (cfg.target, cfg.extra_targets):
        raise ValueError(f"report: the targets of this config are not the scene's ({scene.file}); apply the scene first "
                         f"(report.build does), or the report would name a file its numbers did not come from")
    b = st.budget
    v_map, folds = cfg.velocity_on_map()
    placeholders = {k: {"value": v, "source": src} for k, (v, src) in b.inputs.items()}
    out = {
        "radar": {"band": cfg.band.kind, "center_ghz": cfg.band.center_hz / 1e9, "sweep_ghz": cfg.band.sweep_hz / 1e9,
                  "chirp_us": cfg.chirp.duration_s * 1e6, "idle_us": cfg.chirp.idle_s * 1e6,
                  "n_chirps": cfg.chirp.n_chirps, "slope_mhz_per_us": cfg.slope_hz_per_s / 1e12,
                  "lo_dco_ghz": cfg.dco_center_hz / 1e9, "lo_mult": cfg.lo_mult, "lo_fref_mhz": cfg.lo.fref_hz / 1e6,
                  "lo_loop_bw_mhz": cfg.lo.loop_bw_hz / 1e6, "lo_engine": cfg.lo.engine, "lo_source": st.extras.get("lo_source"),
                  "if_bw_mhz": cfg.rx.if_bw_hz / 1e6, "adc_fs_msps": cfg.rx.adc_fs_hz / 1e6, "adc_bits": cfg.rx.adc_bits,
                  "range_res_rect_m": st.range_res_rect_m, "range_res_m": st.range_res_m,
                  "range_window": cfg.processing.window_range, "doppler_window": cfg.processing.window_doppler,
                  "window_sidelobe_db": st.window_sidelobe_db,
                  "max_range_m": st.extras["max_range_m"], "velocity_res_mps": st.velocity_res_mps,
                  "max_velocity_mps": st.extras["max_velocity_mps"]},
        "target": {"kind": cfg.target.kind, "range_m": cfg.target.range_m, "velocity_mps": cfg.target.velocity_mps,
                   "angle_deg": cfg.target.angle_deg,
                   "rcs_dbsm": b.rcs_dbsm, "rcs_source": b.inputs["rcs_dbsm"][1], "beat_khz": st.beat_hz / 1e3,
                   "doppler_hz": st.doppler_hz, "range_bin": st.range_bin, "doppler_bin": st.doppler_bin,
                   "in_if_band": st.extras["in_if_band"],
                   # where it reads on the map: the Doppler FFT folds a velocity beyond +-max_velocity_mps (``doppler_hz`` and
                   # ``doppler_bin`` above are the physical 2 v / lambda, unfolded); the range is the mid-frame one plus the
                   # Doppler's share of the beat; and how far it moves over the frame, with what that costs its peak
                   # (``detection``: the budget's SNR and Pd are a target that keeps its cell, the ``_moving`` pair has the loss)
                   "velocity_map_mps": v_map, "doppler_folds": folds, "range_map_m": st.extras["range_map_m"],
                   "range_walk_m": cfg.range_walk_m(), "range_walk_cells": cfg.range_walk_m() / st.range_res_rect_m,
                   "range_walk_loss_db": st.extras["range_walk_loss_db"]},
        "scene": config_scene(cfg) if scene is None else scene.provenance(),
        "inputs": placeholders,
        "budget": [{"term": lab, "value": v, "unit": u} for lab, v, u in b.as_rows()],
        # the same rows with the EIRP held to the governing regulatory tier's limit (None where no rule applies)
        "budget_capped": (None if st.budget_capped is None
                          else [{"term": lab, "value": v, "unit": u} for lab, v, u in st.budget_capped.as_rows()]),
        "compliance": st.compliance,
        "detection": {"snr_cell_db": st.snr_cell_db, "snr_chirp_db": st.snr_chirp_db, "pfa": cfg.processing.cfar_pfa,
                      "pd": st.pd, "quant_share_db": b.quant_share_db,
                      # the same with what moving through range cells during the frame takes from the peak (0.2.41)
                      "range_walk_loss_db": st.extras["range_walk_loss_db"],
                      "snr_cell_moving_db": st.snr_cell_db - st.extras["range_walk_loss_db"],
                      "pd_moving": float(pd_swerling0(st.snr_cell_db - st.extras["range_walk_loss_db"], cfg.processing.cfar_pfa)),
                      # how far the target can be at Pd 0.9: by SNR, by the IF band, and which of the two limits (0.2.33)
                      "range_at_pd": st.extras.get("range_at_pd")},
        "phase_noise": {"lo_rms_rad": st.lo_rms_rad, "residual_rms_rad": st.pn_rms_rad,
                        # the levels are the beat signal's ahead of the IF high-pass; ``map_shift_db`` is what the filter adds
                        # on the map, the sideband and the target each passing it at their own beat (0 without it)
                        "floor": [{"offset_m": dr, "per_bin_dbc": v[0], "per_cell_dbc": v[1],
                                   "map_shift_db": (shift := hpf_map_shift_db(cfg, cfg.target.range_m + dr)),
                                   "per_cell_map_dbc": v[1] + shift} for dr, v in st.pn_floor.items()],
                        "local_cell_dbc": st.extras.get("pn_cell_local_dbc"), "mean_cell_dbc": st.extras.get("pn_cell_mean_dbc"),
                        # how much of the quantisation terms repeats chirp to chirp on this ramp (the cycle-accurate run's
                        # reading; it is in the target's Doppler row, not in the per-cell floor) and what that takes
                        # from the map-wide floor (0.2.47)
                        "pattern": st.extras.get("pattern"), "cell_pattern_db": st.extras.get("pn_cell_pattern_db"),
                        "notes": list(st.extras.get("lo_notes") or []), "parked": st.extras.get("lo_parked")},
        "chirp": st.chirp, "nonlinearity": st.nonlinearity,
        "targets": st.targets, "angle": st.angle, "cfar": {**st.cfar, "range_pad": cfg.processing.range_pad},
        "leakage": None if st.leakage is None else {"rows": [{"term": lab, "value": v, "unit": u} for lab, v, u in st.leakage.as_rows()],
                                                     "adc_headroom_db": st.leakage.adc_headroom_db,
                                                     "p1db_margin_db": st.leakage.p1db_margin_db, "p1db_kind": st.leakage.p1db_kind,
                                                     "required_hpf_atten_db": st.leakage.required_hpf_atten_db,
                                                     "blank_recommended_s": st.leakage.blank_recommended_s,
                                                     "steady_clipping": st.leakage.steady_clipping,
                                                     "blank_s": st.leakage.blank_s,
                                                     # for a reader comparing radars (0.2.34): level, which compression point,
                                                     # the SNR it costs, the isolation it would take, and all of it without the filter
                                                     **(st.extras.get("leakage_need") or {})},
    }
    return out


def _compliance_lines(K: dict) -> list:
    """The transmitter against 47 CFR 15.255(c)(2): which tier governs, the
    limit, by how much it is met or missed, the off-time -- every number
    with its source tag, and what the rule leaves open."""
    if not K:
        return []
    lines = ["", f"## Regulatory check ({K['rule']})", ""]
    if not K["applies"]:
        return lines + [f"Not applicable: {K['why']} (band: source: {K['sources']['band']})."]
    src = K["sources"]
    period = "not declared" if K["frame_period_s"] is None else f"{K['frame_period_s'] * 1e3:g} ms"
    lines += [f"Applies: {K['why']} (source: {src['band']}). Transmitter as configured: peak EIRP {K['eirp_dbm']:.1f} dBm = "
              f"conducted {K['conducted_dbm']:.1f} dBm ({K['tx_power_dbm']:g} dBm, source: {src['tx_power_dbm']}, backed off "
              f"{K['tx_backoff_db']:g} dB, source: {src['tx_backoff_db']}) + antenna (source: {src['tx_gain_dbi']})"
              + (f", {K['n_tx']} transmitters in turn (TDM): one on at a time" if K["n_tx"] > 1 else "")
              + f"; one frame is a {K['frame_on_s'] * 1e3:.2f} ms burst, frame period {period}; scenario "
              f"{K['scenario'] or 'not declared'}.", ""]
    if K["governing"] is None:
        return lines + ["No tier of the rule fits this configuration."]
    g = next(t for t in K["tiers"] if t["tier"] == K["governing"])
    lines += [f"Governing tier (the highest limit among those this configuration can use): **{g['label']}**, peak EIRP "
              f"{g['peak_eirp_limit_dbm']:g} dBm (source: {g['sources']['peak_eirp_dbm']})"
              + (f", peak conducted {g['conducted_limit_dbm']:g} dBm (source: {g['sources']['peak_conducted_dbm']})"
                 if g["conducted_limit_dbm"] is not None else "") + ".", "",
              f"**{K['verdict']}.**" + (f" Held to the limit the EIRP is {K['eirp_cap_dbm']:.1f} dBm and the cell SNR "
                                        f"{K['snr_cell_capped_db']:.2f} dB (configured: {K['snr_cell_configured_db']:.2f} dB)."
                                        if "snr_cell_capped_db" in K else ""), "",
              "| tier | band [GHz] | peak EIRP limit [dBm] | sweep inside | scenario | off-time | margin [dB] | min frame period [ms] | usable |",
              "|---|---|---:|---|---|---|---:|---:|---|"]
    for t in K["tiers"]:
        need = "" if t["off_time_required_s"] is None else f" (>= {t['off_time_required_s'] * 1e3:g} ms)"
        tmin = "" if t["min_frame_period_s"] is None else f"{t['min_frame_period_s'] * 1e3:.2f}"
        lines.append(f"| {t['label']} | {t['band_ghz'][0]:g}-{t['band_ghz'][1]:g} | {t['peak_eirp_limit_dbm']:g} | "
                     f"{'yes' if t['in_band'] else 'no'} | {t['scenario']} | {t['off_time']}{need} | {t['eirp_margin_db']:+.1f} | "
                     f"{tmin} | {'yes' if t['usable'] else 'no'} |")
    lines += _occupied_lines(K)
    lines += ["", "Every limit, band edge and off-time figure above is `source: spec` (the rule's current text, through "
              "spec_sources). What the rule leaves open, and how it is read here:", ""]
    return lines + [f"- {r}" for r in K["readings"]]


def _occupied_lines(K: dict) -> list:
    """The chirp's measured occupied band beside the verdict (the verdict itself is on the commanded sweep)."""
    O = K.get("occupied_band")
    if not O:
        return []
    ghz = lambda hz: f"{hz / 1e9:.4f}"                                                               # noqa: E731
    where = lambda d: ("inside the commanded edges by "                                              # noqa: E731
                       f"{d['margin_lo_hz'] / 1e6:.2f} / {d['margin_hi_hz'] / 1e6:.2f} MHz" if d["inside_commanded"]
                       else f"**past a commanded edge** (low {-d['margin_lo_hz'] / 1e6:+.2f} MHz, high {-d['margin_hi_hz'] / 1e6:+.2f} MHz)")
    lines = ["", f"Occupied band, measured ({O['quantity']}: {O['outside_each_limit_pct']:g} % of the mean power outside each limit, "
             f"source: {O['source']}), from the `{O['engine']}` chirp engine's frequency over the ramps: "
             f"**{ghz(O['lo_hz'])}-{ghz(O['hi_hz'])} GHz, {O['bandwidth_hz'] / 1e9:.4f} GHz** "
             f"({100.0 * O['bandwidth_hz'] / O['commanded_bw_hz']:.2f} % of the commanded {O['commanded_bw_hz'] / 1e9:g} GHz), {where(O)}. "
             f"The frequency passes a commanded edge by at most {O['excursion_lo_hz'] / 1e6:.2f} / {O['excursion_hi_hz'] / 1e6:.2f} MHz, for "
             f"{O['time_outside_lo_pct']:.3f} / {O['time_outside_hi_pct']:.3f} % of the time (low / high). "
             "The tiers above are judged on the commanded sweep, the wider band."]
    meas = [t for t in K["tiers"] if t.get("in_band_measured") is not None]
    moved = [t["label"] for t in meas if t["in_band_measured"] != t["in_band"]]
    bw = [t for t in meas if t.get("bandwidth_ok_measured") is not None]
    lines[-1] += (" Judged on the measured band instead, " + ("no tier's \"sweep inside\" would change" if not moved
                                                              else "these tiers' \"sweep inside\" would change: " + "; ".join(moved))
                  + "".join(f"; the bandwidth condition of {t['label']} is {'met' if t['bandwidth_ok_measured'] else 'not met'} by it" for t in bw
                            if t["in_band_measured"]) + ".")
    lines[-1] += f" Where the requirement to measure it stands: {O['codified']}."
    W = O.get("with_idle")
    if W:
        lines += ["", f"If the transmitter stays on through the idle time between ramps, the emission is {ghz(W['lo_hz'])}-{ghz(W['hi_hz'])} GHz "
                  f"({W['bandwidth_hz'] / 1e9:.4f} GHz), {where(W)}; the frequency is under the commanded low edge for "
                  f"{W['time_outside_lo_pct']:.2f} % of the time, by up to {W['excursion_lo_hz'] / 1e6:.2f} MHz. Whether the PA is keyed off "
                  "there is not modelled."]
    return lines


def _parked_lines(K: dict | None, notes: list) -> list:
    """The LO while it is not ramping (lo.parked_lo): where the profile above stops being the answer."""
    if not K:
        return []
    lines = ["", "### The LO while it is not ramping", ""]
    if not K["known"]:
        return lines + ["The profile is read from a file, so its loop is not analysed here: nothing in this report says whether it "
                        "holds while the LO is parked (CW, or `chirp.idle_s` between ramps)."]

    def where(dz: bool, fcw: float) -> str:
        if dz:
            return f"FCW {fcw:g}, an integer: **in the dead zone**"
        return f"FCW {fcw:g}: not in the dead zone (" + ("fractional-N" if abs(fcw - round(fcw)) >= 1e-9 else "enough dither") + ")"

    idle = (f"between ramps (`chirp.idle_s` = {K['idle_s'] * 1e6:g} us, {100 * K['idle_fraction']:.1f} % of the PRI, at the ramp's start "
            f"frequency) {where(K['dead_zone_idle'], K['fcw_idle'])}" if K["idle_s"] > 0 else "no idle time between ramps in this config")
    lines += [f"The profile above is the loop's linear analysis. On the ramp the sweep carries the TDC across its bins every reference "
              f"cycle and the cycle-accurate engine agrees with it. Parked, an integer-N loop with under half a TDC bin of RMS dither at "
              f"the TDC ({K['dither_bins']:.2f} bin here) sits inside one bin and reads more in-band phase noise than this profile: "
              f"at the carrier (CW) {where(K['dead_zone_center'], K['fcw_center'])}; {idle}."
              + (" No number in this report describes the LO there." if K["dead_zone_center"] or (K["idle_s"] > 0 and K["dead_zone_idle"]) else "")]
    if notes:
        lines += ["", "The loop's own analysis notes:", ""] + [f"> {n}" for n in notes]
    return lines


def to_markdown(rep: dict) -> str:
    R, T, D = rep["radar"], rep["target"], rep["detection"]
    lines = [f"# FMCW radar budget: {R['band']}, {R['center_ghz']:g} GHz, B = {R['sweep_ghz']:g} GHz, "
             f"T_c = {R['chirp_us']:g} us x {R['n_chirps']} chirps", "",
             f"Slope {R['slope_mhz_per_us']:g} MHz/us; LO: {R['lo_dco_ghz']:g} GHz ADPLL x{R['lo_mult']} "
             f"(fref {R['lo_fref_mhz']:g} MHz, loop {R['lo_loop_bw_mhz']:g} MHz, chirp engine `{R['lo_engine']}`); "
             f"IF {R['if_bw_mhz']:g} MHz, ADC {R['adc_fs_msps']:g} MS/s x {R['adc_bits']} bit.", "",
             f"Range resolution c/2B {R['range_res_rect_m'] * 100:.2f} cm, with the {R['range_window']} window "
             f"{R['range_res_m'] * 100:.2f} cm (-3 dB; sidelobe {R['window_sidelobe_db']:.1f} dB); max range "
             f"{R['max_range_m']:.2f} m (IF band); velocity resolution {R['velocity_res_mps']:.3f} m/s, "
             f"unambiguous +-{R['max_velocity_mps']:.2f} m/s.", "",
             f"Target: {T['kind']} at {T['range_m']:g} m, {T['velocity_mps']:+g} m/s, RCS {T['rcs_dbsm']:g} dBsm "
             f"(source: {T['rcs_source']}); beat {T['beat_khz']:.1f} kHz (bin {T['range_bin']:.1f}"
             f"{'' if T['in_if_band'] else ', OUTSIDE the IF band'}), Doppler {T['doppler_hz']:+.1f} Hz "
             f"(bin {T['doppler_bin']:+.2f}).", ""]
    S = rep.get("scene") or {}
    if S.get("source") == "file":
        lines += [f"Targets: from `{S['file']}` ({S['n_targets']} targets, SHA-256 `{S['sha256']}`), in the place of the config's own.", ""]
    if T.get("doppler_folds"):
        lines += [f"The target is beyond the unambiguous velocity: on the map it reads {T['velocity_map_mps']:+.2f} m/s "
                  f"(folded {T['doppler_folds']:+d} x {2.0 * R['max_velocity_mps']:.2f} m/s); the map alone cannot tell.", ""]
    if T.get("range_walk_cells", 0.0) >= 1.0:
        lines += [f"The target moves {T['range_walk_m'] * 100:.1f} cm over the frame, {T['range_walk_cells']:.1f} range cells of c/2B: "
                  f"its peak reads at {T['range_map_m']:.3f} m and {T['range_walk_loss_db']:.2f} dB under a standing target's "
                  f"(cell SNR {D['snr_cell_db']:.2f} -> {D['snr_cell_moving_db']:.2f} dB, Pd {D['pd']:.4f} -> {D['pd_moving']:.4f}). "
                  "The budget below is the standing target's.", ""]
    lines += ["## Link budget (radar equation)", ""]
    capped = rep.get("budget_capped")
    if capped:
        lines += ["| term | as configured | at the regulatory limit | unit |", "|---|---:|---:|---|"]
        for row, cap in zip(rep["budget"], capped):
            lines.append(f"| {row['term']} | {row['value']:.2f} | {cap['value']:.2f} | {row['unit']} |")
        lines += ["", "\"At the regulatory limit\": the EIRP is min(configured, the governing tier's limit below) and nothing else is "
                  "changed."]
    else:
        lines += ["| term | value | unit |", "|---|---:|---|"]
        for row in rep["budget"]:
            lines.append(f"| {row['term']} | {row['value']:.2f} | {row['unit']} |")
    lines += ["", f"Detection: cell SNR {D['snr_cell_db']:.1f} dB -> Pd {D['pd']:.4f} at Pfa {D['pfa']:g} "
              f"(Swerling 0, known noise level; the ADC adds {D['quant_share_db']:.2f} dB to the thermal floor).", "",
              "## Inputs and their sources", "", "| input | value | source |", "|---|---:|---|"]
    for k, v in rep["inputs"].items():
        lines.append(f"| {k} | {v['value']:.4g} | {v['source']} |")
    lines += _compliance_lines(rep.get("compliance") or {})
    P = rep["phase_noise"]
    filtered = any(row.get("map_shift_db") for row in P["floor"])
    lines += ["", "## LO phase noise after range correlation", "",
              f"LO {P['lo_rms_rad'] * 1e3:.1f} mrad RMS over [1/T_c, IF]; what the beat sees after the round trip "
              f"{P['residual_rms_rad'] * 1e3:.2f} mrad RMS. Sidelobe floor around the target:", "",
              "| offset [m] | per range bin, one chirp [dBc] | per range-Doppler cell [dBc] |"
              + (" on the map, behind the IF high-pass [dBc] |" if filtered else ""), "|---:|---:|---:|" + ("---:|" if filtered else "")]
    for row in P["floor"]:
        lines.append(f"| {row['offset_m']:g} | {row['per_bin_dbc']:.1f} | {row['per_cell_dbc']:.1f} |"
                     + (f" {row['per_cell_map_dbc']:.1f} |" if filtered else ""))
    if filtered:
        lines += ["", "The levels in dBc are the beat signal's ahead of the IF high-pass. On the map a line and the target have each "
                  "passed the filter at their own beat, so a line farther out than the target stands higher against its peak and a "
                  "nearer one lower; the last column is that."]
    pat = P.get("pattern") or {}
    if pat.get("measured"):
        lines += ["", f"One chirp's range bin holds all the LO puts there; a cell of the map away from the target's Doppler row only "
                  f"what differs chirp to chirp. On this ramp {pat['share']:.2f} (+-{pat['stderr']:.2f}) of the TDC's and the DCO's "
                  f"quantisation is the same on every chirp (read over {pat['chirps']} ramps of the cycle-accurate engine, the loop's "
                  f"noise {'on' if pat['noise'] else 'off: the LO noise is a file, nothing is known to dither the chirp generator'}): "
                  f"a pattern in the target's own Doppler row -- the ghost targets -- and not in the per-cell column, which is "
                  f"{-P['cell_pattern_db']:.1f} dB lower for it averaged over the map."]
    lines += _parked_lines(P.get("parked"), P.get("notes") or [])
    C, N = rep["chirp"], rep["nonlinearity"]
    if C:
        lines += ["", "## Chirp linearity (from the vendored ADPLL loop)", "",
                  f"Engine `{C['engine']}`{' (cycle-accurate: may vouch for spurs)' if C.get('vouches_for_spurs') else ' (linearised: cannot vouch for spurs)'}; "
                  f"direct-path gain used {C['dp_gain_used']:.5f}"
                  + (f" after offline passes eps = {', '.join(f'{e:.2e}' for e in C['dp_cal_passes'])}" if C.get('dp_cal_passes') else "")
                  + f"; the ramp advances the phase {100 * C['ui_per_ref_cycle_p99']:.0f} % of a UI per reference cycle (a description, "
                  f"not a limit: the TDC spans the DCO period) and takes the DCO {100 * C.get('dco_dev_frac_p99', 0.0):.1f} % off its centre "
                  "(the TDC reads the fraction of a cycle against the nominal period, so each reading is off by that share of it).",
                  "",
                  f"Frequency error at the carrier (ramp {N.get('ramp', '?')}): peak {C['peak_hz'] / 1e3:.1f} kHz, RMS "
                  f"{C['rms_hz'] / 1e3:.1f} kHz, floor {C['floor_rms_hz'] / 1e3:.1f} kHz RMS, initial error after the "
                  f"flyback {C['initial_error_hz'] / 1e3:.1f} kHz settled in {C['settle_s'] * 1e9:.0f} ns.", "",
                  f"Range response from that curve alone: -3 dB width {N['width_3db_m'] * 100:.2f} cm "
                  f"(window alone {R['range_res_m'] * 100:.2f} cm), peak sidelobe {N['peak_sidelobe_db']:.1f} dB "
                  f"(window alone {R['window_sidelobe_db']:.1f} dB), ISLR {N['islr_db']:.1f} dB, beat phase "
                  f"perturbation {N['phase_rms_rad'] * 1e3:.1f} mrad RMS."]
        ghosts = N.get("ghosts") or []
        quiet = N.get("ghosts_quiet") or []
        if "ghost_chirps" in N:
            dith = N.get("tdc_dither_lsb", 0.0)
            how = (f"TDC jitter {N['tdc_jitter_s'] * 1e12:g} ps RMS on a {N['tdc_res_s'] * 1e12:g} ps TDC, dithering its quantisation"
                   + (f", and {dith:g} LSB of subtractive TDC dither" if dith else ""))
            noise_on = N.get("ghost_noise_on", True)
            lines += ["", f"Ghost targets: what of the chirp's error stays coherent over {N['ghost_chirps']} ramps with the loop's noise "
                      + ("on " if noise_on else "off (the LO's noise is a file's; the subtractive dither is the loop's and stays on) ")
                      + f"({how}; the cycle-accurate engine vouches for them). A spur under about {N['ghost_limit_dbc']:.0f} dBc "
                      f"cannot be told from the LO's noise in that many ramps."
                      + (f" Undithered (the noise-off curve{', the dither off' if dith else ''}) the strongest is "
                         f"{quiet[0][1]:.1f} dBc at {quiet[0][0]:+.2f} m." if quiet else "")
                      + ("" if ghosts else " None found.")]
        elif ghosts and N.get("ghosts_vouched"):
            lines += ["", "Ghost targets of the chirp's frequency error: the undithered pattern of the cycle-accurate curve. The LO's "
                      "noise is a file's here, so the chirp generator runs with its own noise off and nothing is known to dither "
                      "its TDC; with the loop's own noise (no `lo.profile`) the frame's coherent spurs are what is listed instead:"]
        elif ghosts:
            lines += ["", "Ghost targets of the chirp's frequency error (local maxima of that response beyond the "
                      "window's sidelobes; from a linearised curve: NOT vouched for, invariant #6):"]
        if ghosts:
            lines += ["", "| offset from the target [m] | level [dBc] |", "|---:|---:|"]
            lines += [f"| {dr:+.2f} | {lvl:.1f} |" for dr, lvl in ghosts]
        if C.get("notes"):
            lines += ["", "The loop's own notes on this chirp run:", ""] + [f"> {n}" for n in C["notes"]]
    T2 = rep.get("targets") or []
    if len(T2) > 1:
        lines += ["", "## Targets (milestone 2)", "",
                  "| # | kind | range [m] | velocity [m/s] | on the map [m] | on the map [m/s] | walk [cells] | walk loss [dB] | angle [deg] | RCS [dBsm] | cell SNR [dB] | Pd with the walk | strongest other's skirt here [dBc] | by | masked |",
                  "|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|"]
        for i, t in enumerate(T2):
            on_map = f"{t['velocity_map_mps']:+.2f}" + (f" ({t['doppler_folds']:+d} fold)" if t["doppler_folds"] else "")
            lines.append(f"| {i} | {t['kind']} | {t['range_m']:g} | {t['velocity_mps']:+g} | {t['range_map_m']:.3f} | {on_map} | "
                         f"{t['range_walk_cells']:.1f} | {t['range_walk_loss_db']:.2f} | {t['angle_deg']:g} | {t['rcs_dbsm']:g} | "
                         f"{t['snr_cell_db']:.1f} | {t['pd_moving']:.4f} | "
                         + (f"{t['interference_dbc']:.1f} | {t['interference_kind']} (#{t['interferer']}) | {'yes' if t['masked'] else 'no'} |"
                            if t["interferer"] is not None else "- | - | no |"))
        lines += ["", "The skirt is the other target's response as it moves during the frame, the highest within half a cell "
                  "either way of where this target reads (sampled every 1/16 cell from the offset itself): an envelope -- "
                  "\"a stronger point within a cell or so\" -- not the value at the exact offset, and not a detection verdict.  "
                  "The table below is."]
        if any(t.get("cfar") for t in T2):
            def num(x, fmt):
                return "never" if x is None else format(x, fmt)
            lines += ["", "### The map's CA-CFAR with the whole table on it", "",
                      "Each target in its own strongest cell, the other targets' responses in that cell and in its training "
                      "cells.  A target's carrier phase turns once per half wavelength of range, so every figure is given "
                      "for *any phase* (the others' phases averaged over) and *as given* (the phases the table's ranges give).  "
                      "\"Pd 0.9 needs\" is the SNR this target's cell would read alone at which it reaches Pd 0.9, every echo "
                      "on the map scaled together; \"never\": no SNR gets there (the ceiling is the Pd without any noise).  "
                      "The figures belong to where the table puts the targets on the grid: half a cell elsewhere they can be "
                      "several dB different.  \"±\" is the sampling error of the average over the phases (the spread of 16 "
                      "consecutive blocks of the phase sets; the sets are quadrupled from 256 up to 4096 while a probability's "
                      "error is above 0.005).", "",
                      "| # | SNR in its cell [dB] | Pd alone | Pd, any phase | Pd, as given | Pd 0.9 needs: alone [dB] | any phase [dB] | as given [dB] | "
                      "ceiling, any phase | training cells: others' power [dBc] | threshold rise [dB] | phase sets |",
                      "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]

            def pm(x, se, fmt, floor):
                return format(x, fmt) + (f" ± {se:{fmt}}" if se is not None and se >= floor else "")
            near = False
            for i, t in enumerate(T2):
                c = t.get("cfar")
                if not c:
                    lines.append(f"| {i} | - | - | - | - | - | - | - | - | - | - | - |")
                    continue
                near = near or c["pd90_near_ceiling"]
                needs = "never" if c["snr_pd90_scene_db"] is None else (pm(c["snr_pd90_scene_db"], c["snr_pd90_scene_se_db"], ".2f", 0.005)
                                                                        + (" †" if c["pd90_near_ceiling"] else ""))
                lines.append(f"| {i} | {c['snr_db']:.1f} | {c['pd_alone']:.4f} | {pm(c['pd_scene'], c['pd_scene_se'], '.4f', 5e-5)} | "
                             f"{c['pd_scene_geometric']:.4f} | {num(c['snr_pd90_alone_db'], '.2f')} | {needs} | "
                             f"{num(c['snr_pd90_scene_geometric_db'], '.2f')} | {pm(c['pd_scene_limit'], c['pd_scene_limit_se'], '.3f', 5e-4)} | "
                             f"{'-' if c['training_others_dbc'] is None else format(c['training_others_dbc'], '.1f')} | {c['threshold_rise_db']:.2f} | "
                             f"{c['phase_draws']} |")
            if near:
                lines += ["", "† The ceiling is within 0.05 of 0.9: this figure is set by how the curve creeps up to its ceiling, not by "
                          "the noise.  It moves by many dB -- or to \"never\" -- with where the targets sit within their cells and with "
                          "the frame length; read the ceiling, not the dB."]
    A = rep.get("angle") or {}
    if A:
        lines += ["", "## Angle (TDM-MIMO virtual array)", "",
                  f"{A['n_virtual']} virtual elements ({'a filled line' if A['filled'] else 'not a filled line'}), aperture "
                  f"{A['aperture_m'] * 1e3:.1f} mm; beamwidth {A['beamwidth_deg']:.2f} deg at the target's {rep['target'].get('angle_deg', 0):g} deg; "
                  f"Cramer-Rao bound {A['crlb_sigma_deg']:.3f} deg RMS at {A['snr_element_db']:.1f} dB per element; estimate "
                  f"{A['theta_est_deg']:+.3f} deg (sidelobe {A['peak_sidelobe_db']:.1f} dB).", "",
                  *([f"Expected scatter of this estimator {A['sigma_expected_deg']:.3f} deg RMS = the bound x "
                     f"{A['factor_element_pattern']:.3f} (element pattern) x {A['factor_scalloping']:.3f} (range / Doppler cell scalloping) x "
                     f"{A['factor_angle_window']:.3f} (angle window against uniform weights) x {A['factor_doppler_estimate']:.3f} "
                     f"(the TDM compensation's Doppler estimate); per-element cell SNR as processed {A['snr_element_cell_db']:.1f} dB.", ""]
                    if "sigma_expected_deg" in A else []),
                  f"Biases: RX mutual coupling ({A['coupling_source']}"
                  + (f", {A['coupling_max_offdiag_db']:.1f} dB adjacent" if A['coupling_max_offdiag_db'] is not None else "")
                  + f", {'calibrated' if A['coupling_calibrated'] else 'uncalibrated'}) {A['coupling_bias_deg']:+.3f} deg; the TDM Doppler phase "
                  f"would give {A['tdm_bias_uncompensated_deg']:+.3f} deg uncompensated. Unambiguous velocity under TDM "
                  f"+-{A['max_velocity_mps']:.2f} m/s.", "",
                  f"The sweep: the edge virtual element's beat sits {A['edge_shift_bins']:.3f} range bins off (window taper "
                  f"{A['edge_taper_db']:.3f} dB); a phase-shifter-steered TX beam aligned at f_c would squint "
                  f"{A['tx_beam_squint_deg'][0]:+.2f} / {A['tx_beam_squint_deg'][1]:+.2f} deg at the sweep's edges "
                  f"(FR2 400 MHz: {A['fr2_400mhz_squint_deg'][0]:+.2f} / {A['fr2_400mhz_squint_deg'][1]:+.2f} deg)."]
    CF = rep.get("cfar") or {}
    if CF:
        lines += ["", "## CA-CFAR on this map", "",
                  f"{CF['n_train']} training cells are worth {CF['n_train_eff']:.1f} independent ones (the range window and x{CF['range_pad']} "
                  f"padding span {CF['correlation_length_range']:.1f} padded cells per look, the Doppler window {CF['correlation_length_doppler']:.1f}); "
                  f"the guard is {CF['guard_bins_range']:g} range bins / {CF['guard_bins_doppler']:g} Doppler bins, and the training cells' mean "
                  f"power correlation with the cell under test is {CF['cut_correlation']:.4f}.", "",
                  f"Design Pfa {CF['pfa_design']:g} -> per cell {CF['pfa_cell']:.3g} (exact; the noisier threshold alone would give "
                  f"{CF['pfa_training_only']:.2g}, the test cell lifting its own threshold alone {CF['pfa_cut_only']:.2g}). "
                  f"A noise-only frame: {CF['cells_in_band']} cells in the IF band = {CF['independent_looks']:.0f} independent looks, "
                  f"{CF['false_alarm_cells_per_frame']:.1f} false-alarm cells expected.", "",
                  (f"The map is a sum of {CF['n_looks']} looks: threshold factor {CF['threshold_factor']:.2f} "
                   f"(the single-look factor would cost {CF['single_look_factor_penalty_db']:.1f} dB). " if CF.get("n_looks", 1) > 1 else "")
                  + f"The target at {CF['snr_look_db']:.1f} dB per look: Pd {CF['pd_target']:.3f}; a Pd of 0.9 takes {CF['snr_pd90_db']:.2f} dB per look"
                  + (f" (CFAR loss {CF['cfar_loss_db']:.2f} dB, the target's own leak into its training cells included)" if "cfar_loss_db" in CF else "")
                  + f". The chirp's ghost targets add {CF['ghost_detections_per_frame']:.2f} detections per frame"
                  + ("" if CF.get("ghosts_vouched") or not CF.get("ghosts") else " (not vouched: linearised chirp engine)") + "."]
        RP = D.get("range_at_pd")
        if RP:
            lines += ["", f"How far at Pd {RP['pd']:g}: the SNR of one look falls to the {RP['snr_required_db']:.2f} dB the CA-CFAR needs at "
                      + (f"{RP['snr_limited_range_m']:.2f} m" if RP["snr_limited_range_m"] > 0.0 else "no range (it is under it from the nearest range on)")
                      + f"; the IF band holds targets out to {RP['if_band_range_m']:.2f} m. The radar reaches **{RP['range_m']:.2f} m**, limited by "
                      + ("the IF band (past it the echo is filtered out whatever its SNR)" if RP["limited_by"] == "if_band" else "the SNR")
                      + ". The SNR here is the link budget's as the target moves out (the radar equation, the oxygen, the IF high-pass at "
                      "each range's beat); not in it: " + ", ".join(RP["not_included"]) + "."]
        if CF.get("ghosts"):
            lines += ["", "| ghost at [m] | level [dBc] | on the map [dBc] | floor where it sits [dBc] | SNR [dB] | Pd | in view |",
                      "|---:|---:|---:|---:|---:|---:|---|"]
            lines += [f"| {g['range_m']:.2f} | {g['level_dbc']:.1f} | {g['level_map_dbc']:.1f} | {g['floor_dbc']:.1f} | {g['snr_db']:.1f} | "
                      f"{g['pd']:.3f} | {'yes' if g['in_view'] else 'no'} |" for g in CF["ghosts"]]
            lines += ["", "A ghost's SNR is its level on the map (behind the IF high-pass, where one is on) over the floor where it sits: "
                      "the target's own floor moved to the ghost's beat, plus the target's LO-noise sideband at the ghost's offset."]
    LK = rep.get("leakage")
    if LK:
        lines += ["", "## TX-RX leakage", "", "| term | value | unit |", "|---|---:|---|"]
        lines += [f"| {row['term']} | {row['value']:.2f} | {row['unit']} |" for row in LK["rows"]]
        if "snr_loss_db" in LK:
            W, crit = LK["without_hpf"], LK["snr_loss_criterion_db"]
            need = lambda d: ("under any isolation asked" if d["isolation_needed_db"] == 0.0                     # noqa: E731
                              else f"{d['isolation_needed_db']:.1f} dB")
            spare = lambda d: (f"{d['isolation_spare_db']:.1f} dB to spare" if d["isolation_spare_db"] >= 0.0    # noqa: E731
                               else f"{-d['isolation_spare_db']:.1f} dB short")
            lines += ["", f"What it costs: the leakage ({LK['level_rx_dbm']:.1f} dBm at the receiver, {LK['isolation_db']:g} dB of isolation, "
                      f"source: {LK['isolation_source']}; a beat of {LK['beat_hz'] / 1e3:g} kHz from a path delay of "
                      f"{LK['path_delay_s'] * 1e9:g} ns, source: {LK['path_delay_source']}) takes **{LK['snr_loss_db']:.2f} dB** off the SNR; it meets the "
                      f"{LK['p1db_kind']} compression point with {LK['p1db_margin_db']:+.1f} dB of margin. It would cost {crit:g} dB at "
                      f"{need(LK)} of isolation: {spare(LK)}."
                      + (f" Without the IF high-pass the same leakage is an in-band signal: {W['snr_loss_db']:.2f} dB off the SNR, "
                         f"{W['p1db_margin_db']:+.1f} dB against the {W['p1db_kind']} point, and {crit:g} dB at {need(W)} of isolation "
                         f"({spare(W)}). The filter is worth {W['isolation_needed_db'] - LK['isolation_needed_db']:.1f} dB of isolation."
                         if LK["hpf"] else " There is no IF high-pass in this configuration: the leakage is an in-band signal.")]
    return "\n".join(lines) + "\n"


def sources_markdown() -> str:
    lines = ["## Every sourced number", "", "| key | value | unit | source |", "|---|---:|---|---|"]
    for k, e in all_entries().items():
        lines.append(f"| {k} | {e.value} | {e.unit} | {e.source} |")
    return "\n".join(lines) + "\n"


def build(cfg: RadarConfig, scene: Scene | None = None) -> dict:
    """The report of ``cfg``; with ``scene`` its targets are that table's, in
    the place of the config's own (``scene.load_scene``)."""
    if scene is not None:
        cfg = scene.apply(cfg)
    return report(cfg, run_statistical(cfg), scene)


__all__ = ["report", "to_markdown", "sources_markdown", "build", "REPORT_OFFSETS_M"]
