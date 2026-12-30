"""The statistical engine: the range-Doppler map's SNR, sidelobes and detection
probability in closed form (invariant #3: this is the main engine).

Nothing here is simulated with noise.  The point target's cell SNR comes
from the radar equation and the windows' coherent gains (``link.budget``);
the phase-noise sidelobes from the range-correlated residual PSD and the
range FFT's noise bandwidth (``phase_noise``); the resolution and the window
sidelobes from the window's own spectrum; the chirp-nonlinearity sidelobes
from the chirp engine's frequency-error curve fed straight into one range
FFT (``nonlinearity_profile``: the beat phase a frequency error ``f_err(t)``
leaves is ``2 pi integral_{t - tau}^{t} f_err``, which is what the time
engine's mixer produces from the same curve -- tests/test_engines.py holds
the two together).  The time engine (``timedomain``) exists to check these
numbers on a real waveform, not to produce them.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

from ..chirp import ChirpEngine, ChirpResult, noisy_chirp, quiet_chirp
from ..config.loader import apply_overrides
from ..config.schema import C0, RadarConfig
from ..link.budget import LinkBudget, detection_range_m, link_budget, with_compression
from ..link.compliance import check as compliance_check
from ..link.leakage import LeakageBudget, leakage_budget, leakage_need
from ..link.occupied import chirp_occupied_band
from ..lo import CURVE_TERMS, PATTERN_TERMS, LOProfile, parked_lo
from ..mimo import VirtualArray
from ..phase_noise import RangeCorrelation
from ..processing.cfar import threshold_factor
from ..processing.cfarstats import cfar_pd, cfar_snr_for_pd, cfar_statistics, correlation_length
from ..processing.detection import pd_swerling0, snr_for_pd
from ..processing.iffilter import hpf_attenuation_db, hpf_response
from ..processing.rd import LOCAL_FLOOR_BINS, power_db, range_axis_m, range_fft, read_peak, velocity_axis_mps
from ..processing.windows import (coherent_gain_db, enbw_bins, mainlobe_width_bins, peak_sidelobe_db, range_window, spectrum_db,
                                  window)

TWOPI = 2.0 * np.pi

#: range offsets [m] from the target the report tabulates the phase-noise floor at
REPORT_OFFSETS_M = (0.1, 0.25, 0.5, 1.0, 2.0, 5.0)


@dataclass
class StatResult:
    budget: LinkBudget
    beat_hz: float
    doppler_hz: float
    range_bin: float                    # the target's beat frequency in (unpadded) range bins
    doppler_bin: float                  # the Doppler frequency in (unpadded) Doppler bins, from the centre
    snr_cell_db: float
    snr_chirp_db: float
    pd: float                           # at the config's CFAR pfa, known noise level (no CFAR loss)
    range_res_rect_m: float             # c / 2B
    range_res_m: float                  # the window's -3 dB mainlobe x c / 2B
    range_res_rayleigh_m: float         # the window's lobe at -3.92 dB x c / 2B (= c / 2B for rect)
    velocity_res_mps: float
    window_sidelobe_db: float           # the range window's highest sidelobe
    pn_floor: dict = field(default_factory=dict)      # offset [m] -> (single-chirp dBc per bin, per RD cell)
    pn_rms_rad: float = 0.0             # residual phase RMS over [1 / T_c, if_bw]
    lo_rms_rad: float = 0.0             # the LO's own, same band
    nonlinearity: dict = field(default_factory=dict)  # from the chirp curve: width, sidelobe, ISLR
    chirp: dict = field(default_factory=dict)         # the chirp engine's metrics
    targets: list = field(default_factory=list)       # milestone 2: one row per point target (the primary first)
    angle: dict = field(default_factory=dict)         # milestone 2: the virtual array's angle metrics
    leakage: LeakageBudget | None = None              # milestone 2: TX-RX leakage budget (None when off)
    cfar: dict = field(default_factory=dict)          # what the windows and padding make of the CA-CFAR's Pfa
    compliance: dict = field(default_factory=dict)    # the transmitter against 47 CFR 15.255(c)(2) (link/compliance.py)
    budget_capped: LinkBudget | None = None           # the budget with the EIRP held to the governing tier's limit
    extras: dict = field(default_factory=dict)


def scalloping_loss_db(cfg: RadarConfig) -> tuple[float, float]:
    """``(range, Doppler)`` loss [dB] of reading the target at the nearest
    cell of the (padded) grids instead of at its exact frequency: the
    window's spectrum at the fractional-bin offset.  A Hann window loses
    1.4 dB half a bin out; the padding factors put the grid closer."""
    n, m = cfg.n_samples, cfg.chirp.n_chirps
    p = cfg.processing
    dims = ((p.window_range, cfg.beat_hz() * cfg.chirp.duration_s, p.range_pad, n, cfg.n_blank),
            (p.window_doppler, cfg.doppler_hz() * cfg.chirp.pri_s * m, p.doppler_pad, m, 0))
    out = []
    for name, bin_, pad, length, n_blank in dims:
        frac = bin_ * pad - round(bin_ * pad)          # offset from the nearest padded cell, in padded bins
        w = range_window(name, length, n_blank)
        k = np.arange(length)
        resp = np.abs(np.sum(w * np.exp(-2j * np.pi * (frac / pad) * k / length))) / np.sum(w)
        out.append(float(-20.0 * np.log10(max(resp, 1e-300))))
    return out[0], out[1]


def pn_floor_mean_cell(cfg: RadarConfig, rc: RangeCorrelation, exclude_m: float) -> float:
    """The phase-noise floor per range-Doppler cell averaged over the IF
    band's range bins farther than ``exclude_m`` from the target, relative
    to the target's peak (linear): what a map-wide noise estimate (the time
    engine's) sees of the LO noise on top of the thermal floor."""
    n = cfg.n_samples
    df = cfg.rx.adc_fs_hz / n
    n_if = int(cfg.rx.if_bw_hz / df)
    offs = (np.arange(n_if) - round(cfg.beat_hz() / df)) * df
    dr = np.abs(offs) / cfg.slope_hz_per_s * C0 / 2.0
    bins = np.arange(n_if)[dr > exclude_m]
    offs = offs[dr > exclude_m]
    enbw = enbw_bins(range_window(cfg.processing.window_range, n, cfg.n_blank)) * df
    lvl = beat_sideband(cfg, rc).sidelobe_dbc(offs, enbw) + rd_cell_pn_offset_db(cfg)
    if cfg.rx.hpf_corner_hz > 0.0:
        # the sideband is part of the beat signal: each bin of it passes the IF high-pass at its own frequency
        f = np.maximum(bins, 1) * df
        lvl = lvl + (hpf_attenuation_db(cfg.beat_hz(), cfg.rx.hpf_corner_hz, cfg.rx.hpf_order)
                     + 20.0 * np.log10(hpf_response(f, cfg.rx.hpf_corner_hz, cfg.rx.hpf_order)))
    return float(np.mean(10.0 ** (lvl / 10.0)))


def pn_floor_local_cell(cfg: RadarConfig, rc: RangeCorrelation, range_m: float | None = None, sb=None) -> float:
    """The phase-noise floor per range-Doppler cell in the range
    neighbourhood of ``range_m`` (the target's own when ``None``), relative
    to the target's peak (linear): the mean over the bins
    ``LOCAL_FLOOR_BINS`` away on either side, the cells the time engine's
    local floor and a CFAR's training cells read.

    Around the target that is far under the map-wide mean -- the round trip
    cancels the LO's noise close to the carrier, which is where these bins
    are -- and around a ghost it is the target's sideband at the ghost's
    offset.  With the IF high-pass on each bin passes it at its own beat."""
    df = cfg.rx.adc_fs_hz / cfg.n_samples
    centre = cfg.beat_hz() if range_m is None else cfg.slope_hz_per_s * cfg.tau_s(range_m)
    k = np.arange(LOCAL_FLOOR_BINS[0], LOCAL_FLOOR_BINS[1] + 1) * df
    f = np.abs(np.concatenate([centre - k[::-1], centre + k]))               # under zero folds to its mirror
    f = f[(f > 0.5 * df) & (f < cfg.rx.if_bw_hz)]
    offs = f - cfg.beat_hz()
    offs = offs[np.abs(offs) >= LOCAL_FLOOR_BINS[0] * df]                    # never the target's own lobe
    if offs.size == 0:
        return 0.0
    enbw = enbw_bins(range_window(cfg.processing.window_range, cfg.n_samples, cfg.n_blank)) * df
    lvl = (beat_sideband(cfg, rc) if sb is None else sb).sidelobe_dbc(offs, enbw) + rd_cell_pn_offset_db(cfg)
    if cfg.rx.hpf_corner_hz > 0.0:
        lvl = lvl + (hpf_attenuation_db(cfg.beat_hz(), cfg.rx.hpf_corner_hz, cfg.rx.hpf_order)
                     + 20.0 * np.log10(hpf_response(cfg.beat_hz() + offs, cfg.rx.hpf_corner_hz, cfg.rx.hpf_order)))
    return float(np.mean(10.0 ** (lvl / 10.0)))


def rd_cell_pn_offset_db(cfg: RadarConfig) -> float:
    """How much lower than the single-chirp range-bin level the phase-noise
    floor sits per range-Doppler cell: the noise-like sideband spreads over
    the Doppler bins while the tone gains the window's coherent gain -- over
    the chirps of one Doppler FFT, which under TDM are one transmitter's
    share of the frame (until 0.2.47 the whole frame's: 10 log10(n_tx) too
    low, 3 dB with two transmitters)."""
    return -coherent_gain_db(window(cfg.processing.window_doppler, cfg.chirp.n_chirps // cfg.mimo.n_tx))


def beat_sideband(cfg: RadarConfig, rc: RangeCorrelation):
    """The exact (Gaussian) sideband spectrum of the beat tone on a grid
    spanning +-4 x the IF band, the residual out to the envelope grid's
    Nyquist taken from the carrier."""
    return rc.beat_sideband(4.0 * cfg.rx.if_bw_hz, 1 << 16, 0.5 * cfg.sim.time_osr * cfg.band.sweep_hz)


def pn_floor_table(cfg: RadarConfig, offsets_m=REPORT_OFFSETS_M, rc: RangeCorrelation | None = None,
                   window_name: str | None = None, exact: bool = True, rc_cell: RangeCorrelation | None = None) -> dict:
    """Phase-noise sidelobe at each range offset from the target [dBc]:
    ``(per range bin of one chirp, per range-Doppler cell)``.  ``exact``
    uses the Gaussian-phase spectrum (every order); ``False`` the
    first-order ``S_res / 2``.

    One chirp's range bin holds all the LO puts there.  A cell of the map
    away from the target's Doppler row holds only what differs chirp to
    chirp: ``rc_cell`` is the round trip of that part of the profile
    (``LOProfile.varying``; the whole of it when ``None``, which calls a
    quantisation pattern noise).  Both are against the tone at its full
    processing gain, not against a peak that reads lower off the grid."""
    rc = RangeCorrelation.from_config(cfg) if rc is None else rc
    name = cfg.processing.window_range if window_name is None else window_name
    enbw = enbw_bins(range_window(name, cfg.n_samples, cfg.n_blank)) / cfg.chirp.duration_s
    cell = rd_cell_pn_offset_db(cfg)
    sb = beat_sideband(cfg, rc) if exact else None
    level = lambda s, r, df: float(s.sidelobe_dbc(df, enbw)) if s is not None else float(r.sidelobe_dbc(df, enbw))   # noqa: E731
    sb_cell = sb if rc_cell is None else (beat_sideband(cfg, rc_cell) if exact else None)
    out = {}
    for dr in offsets_m:
        df = cfg.slope_hz_per_s * cfg.tau_s(dr)
        out[float(dr)] = (level(sb, rc, df), level(sb_cell, rc if rc_cell is None else rc_cell, df) + cell)
    return out


def _ramp_beat(cfg: RadarConfig, chirp: ChirpResult, k: int, psi: np.ndarray | None = None) -> tuple[np.ndarray, np.ndarray]:
    """``(beat on the ADC grid, psi(t) - psi(t - tau) there)`` of ramp ``k``:
    the chirp's carrier phase error on the ideal beat tone, on the reference
    grid (the flyback transient's sidebands reach tens of MHz), then the IF
    brick wall and the ADC rate exactly as the time engine applies them; on
    the ADC grid directly when the reference is not a multiple of the ADC
    clock."""
    n = cfg.n_samples
    fs = cfg.rx.adc_fs_hz
    t_ref = np.arange(chirp.f_err_dco_hz.size) / chirp.fref_hz
    psi = chirp.phase_err_carrier_rad() if psi is None else psi
    t0 = k * chirp.pri_cycles / chirp.fref_hz
    tau = cfg.tau_s()
    up = chirp.fref_hz / fs
    if abs(up - round(up)) < 1e-9 and round(up) > 1:
        n_fine = n * int(round(up))
        t = np.arange(n_fine) / chirp.fref_hz
        dpsi = np.interp(t0 + t, t_ref, psi) - np.interp(t0 + t - tau, t_ref, psi)
        fine = np.exp(1j * (TWOPI * cfg.beat_hz() * t + dpsi))
        f_fine = np.fft.fftfreq(n_fine, d=1.0 / chirp.fref_hz)
        spec = np.where(np.abs(f_fine) <= cfg.rx.if_bw_hz, np.fft.fft(fine), 0.0)
        f_adc = np.fft.fftfreq(n, d=1.0 / fs)
        idx = np.rint(f_adc * cfg.chirp.duration_s).astype(int) % n_fine
        beat = np.fft.ifft(spec[idx]) * (n / n_fine)
        dpsi = dpsi[:: int(round(up))]
    else:
        t = np.arange(n) / fs
        dpsi = np.interp(t0 + t, t_ref, psi) - np.interp(t0 + t - tau, t_ref, psi)
        beat = np.exp(1j * (TWOPI * cfg.beat_hz() * t + dpsi))
    return beat, dpsi


def ramp_spectra(cfg: RadarConfig, chirp: ChirpResult, first: int = 1) -> np.ndarray:
    """The range spectra of the chirp's ramps from ``first`` on (the first
    one still carries the loop's settling), padded like the map: the LO's
    error on the ideal beat tone and nothing else."""
    psi = chirp.phase_err_carrier_rad()
    ramps = range(min(first, chirp.n_chirps - 1), chirp.n_chirps)
    return np.stack([range_fft(_ramp_beat(cfg, chirp, k, psi)[0], cfg.processing.window_range, cfg.processing.range_pad, cfg.n_blank)
                     for k in ramps])


def pattern_share(cfg: RadarConfig, chirp: ChirpResult, prof: LOProfile | None = None, spec: np.ndarray | None = None) -> dict:
    """How much of the LO's quantisation terms is a pattern on this ramp:
    the share of ``lo.PATTERN_TERMS`` that is the same on every chirp, read
    off a cycle-accurate run.

    The linear budget calls the TDC's quantisation white noise.  On a ramp
    the TDC's input walks the same path on every chirp, so its error repeats
    unless something dithers it -- the TDC's own jitter, the loop's noise,
    the subtractive dither.  What repeats is the ghost targets' row of the
    map; only the rest is noise in the other rows.  Which is which no
    closed form says for a loop (Gaussian dither of ``sigma`` on a step
    ``Delta`` leaves ``6 / pi^2 sum_k exp(-4 pi^2 k^2 sigma^2 / Delta^2) /
    k^2`` of the error a function of the input, and that fits what is read
    here once the loop's own noise is given 0.36 ps and 12 % is taken as
    never repeating -- two numbers that are this loop's, cairn/chirp-engine.md),
    so it is measured: over the ramps of ``chirp`` the part of each range
    bin's power that differs ramp to ramp, against what the profile says
    the curve carries (``LOProfile.in_record`` with the loop's noise on,
    the curve's terms with it off), the difference laid to the quantisation
    terms over the IF band beyond 15 bins of the tone.

    ``share`` is clipped to 0 ... 1 (``raw`` is what was read, ``stderr``
    its standard error from the ramps); ``measured`` is False -- and the
    share 0, every term noise -- when the run is not the cycle-accurate
    engine's, has fewer than four ramps to compare, or the profile has no
    breakdown to lay the difference to."""
    prof = LOProfile.from_config(cfg) if prof is None else prof
    names = [k for k in PATTERN_TERMS if prof.components and k in prof.components]
    out = {"share": 0.0, "measured": False, "chirps": 0, "noise": bool(chirp.noise)}
    if chirp.engine != "event" or not names or chirp.n_chirps < 5 or (chirp.noise and prof.in_record is None):
        return out
    spec = ramp_spectra(cfg, chirp) if spec is None else spec
    m = spec.shape[0]
    coh = np.abs(spec.mean(axis=0)) ** 2
    inc = np.mean(np.abs(spec) ** 2, axis=0)
    i = int(np.argmax(coh))
    varying = np.maximum(inc - coh, 0.0) * m / (m - 1) / coh[i]                # per ramp, per bin, rel. the peak
    n, pad = cfg.n_samples, cfg.processing.range_pad
    df = cfg.rx.adc_fs_hz / n
    k = np.arange(coh.size)
    f_bin = np.where(k > coh.size // 2, k - coh.size, k) * df / pad
    off = f_bin - f_bin[i]
    use = (np.abs(off) > 15 * df) & (f_bin > 0.5 * df) & (f_bin < cfg.rx.if_bw_hz)
    if not np.any(use):
        return out
    win = range_window(cfg.processing.window_range, n, cfg.n_blank)
    enbw = enbw_bins(win) * df

    def level(s):
        p = LOProfile(prof.f_hz, np.maximum(s, 1e-300), prof.carrier_hz, prof.mult, "part", (), None, ())
        return 10.0 ** (beat_sideband(cfg, RangeCorrelation(p, cfg.tau_s())).sidelobe_dbc(off[use], enbw) / 10.0)

    carried = level(prof.in_record if chirp.noise else sum(prof.components[t] for t in CURVE_TERMS if t in prof.components))
    quant = level(sum(prof.components[t] for t in names))
    weight = float(np.sum(quant / carried))
    raw = float(np.sum(1.0 - varying[use] / carried)) / weight
    looks = max(float(np.count_nonzero(use)) / correlation_length(win, pad), 1.0)
    out.update({"share": float(min(max(raw, 0.0), 1.0)), "raw": raw, "measured": True, "chirps": m,
                "stderr": float(np.count_nonzero(use)) / math.sqrt(looks * (m - 1)) / weight})
    return out


@dataclass(frozen=True)
class FrameLO:
    """The LO as one frame's map sees it (``frame_lo``)."""
    profile: LOProfile
    rc: RangeCorrelation                  # the whole spectrum at the primary target's round trip: the carrier, the bin's skirt
    rc_cell: RangeCorrelation             # what differs chirp to chirp: the floor of every cell off the target's Doppler row
    pattern: dict                         # ``pattern_share``'s reading (share 0 without a cycle-accurate run)
    chirp: ChirpResult | None             # the run handed in, or the three quiet ramps made here
    live: ChirpResult | None              # the run that stands for the frame's LO, and its ramps' spectra
    live_spec: np.ndarray | None


def frame_lo(cfg: RadarConfig, chirp: ChirpResult | None = None) -> FrameLO:
    """The two range correlations every per-cell figure is read from, built
    in one place: the report (``run_statistical``) and ``scene_cfar`` asked
    on its own take them from here, so they cannot be two spectra (until
    0.2.49 ``scene_cfar(cfg)`` alone built the whole LO's, the report the
    varying part: fmcw_radar#76).

    How much of the quantisation is a pattern on this ramp -- the same on
    every chirp, in the target's own Doppler row, not noise in the others --
    is the cycle-accurate run's to say, so the chirp generator runs first."""
    prof = LOProfile.from_config(cfg)
    rc = RangeCorrelation(prof, cfg.tau_s())
    if chirp is None and cfg.lo.engine != "ideal":
        chirp = ChirpEngine(cfg).run(noise=False, n_chirps=min(3, cfg.chirp.n_chirps))
    live = live_spec = None
    pattern = {"share": 0.0, "measured": False, "chirps": 0, "noise": False}
    if chirp is not None and chirp.engine == "event":
        # the run that stands for the frame's LO: the loop with its noise on when the LO is the loop itself; under a
        # noise file the chirp generator runs with its own noise off (the noise is the file's)
        n_live = min(max(cfg.time_chirps(), 5), 64)
        live = (chirp if chirp.noise else noisy_chirp(cfg, n_chirps=n_live) if cfg.lo.profile is None
                else quiet_chirp(cfg, n_live))
        live_spec = ramp_spectra(cfg, live)
        pattern = pattern_share(cfg, live, prof, live_spec)
    # what differs chirp to chirp: the LO's floor in every cell off the target's own Doppler row
    rc_cell = RangeCorrelation(prof.varying(pattern["share"]), cfg.tau_s()) if pattern["share"] > 0.0 else rc
    return FrameLO(prof, rc, rc_cell, pattern, chirp, live, live_spec)


def leakage_squeeze(cfg: RadarConfig) -> tuple[float, float]:
    """What the TX leakage's drive of the receiver's compression stages
    takes from a weak echo and from the thermal noise [dB]: (0, 0) without
    a leakage path."""
    leak = leakage_budget(cfg, link_budget(cfg))
    return (leak.compression_signal_db, leak.compression_noise_db) if leak is not None else (0.0, 0.0)


def coherent_spurs(cfg: RadarConfig, chirp: ChirpResult, first: int = 1, n_max: int = 6, floor_db: float = -70.0,
                   spec: np.ndarray | None = None) -> dict:
    """The chirp's deterministic spurs as a frame sees them: what of the
    LO's error is the same on every ramp.  The ramps' range spectra are
    averaged coherently (the zero-Doppler row of a frame at rest) and
    incoherently; a spur is a local maximum of the coherent mean, beyond the
    window's own sidelobes and above ``floor_db``, that the ramps' *noise*
    would not leave in a mean of M.  That noise is ``(incoherent -
    coherent) / (M - 1)`` per bin, estimated from M - 1 looks, so the test
    is a CA-CFAR's: the factor ``K (p^(-1/K) - 1)`` with K = M - 1 and p set
    for one false spur in a hundred searches over the profile's independent
    bins (15 dB at 8 ramps, 11 dB at 64).  With the loop's noise on, the
    TDC's jitter dithers its quantisation and little is left; with it off
    the same search returns the undithered pattern.

    Returns ``ghosts`` [(range offset [m], level [dBc])], the number of
    ramps, and ``limit_dbc``: the median level under which a spur cannot be
    told from the LO's noise in that many ramps."""
    pad = cfg.processing.range_pad
    spec = ramp_spectra(cfg, chirp, first) if spec is None else spec
    m = spec.shape[0]
    coh = np.abs(spec.mean(axis=0)) ** 2
    inc = np.mean(np.abs(spec) ** 2, axis=0)
    i = int(np.argmax(coh))
    n_bins = coh.size
    axis = (np.arange(n_bins) - n_bins // 2) * (cfg.range_resolution_m / pad)
    coh_db = np.roll(10.0 * np.log10(np.maximum(coh / coh[i], 1e-300)), n_bins // 2 - i)
    noise = np.roll(np.maximum(inc - coh, 0.0) / max(m - 1, 1) / coh[i], n_bins // 2 - i)   # in the mean, per bin, rel. the peak
    far = np.abs(axis) > 15 * cfg.range_resolution_m
    if m > 1:
        looks = max(float(np.count_nonzero(far)) / correlation_length(range_window(cfg.processing.window_range, cfg.n_samples,
                                                                                    cfg.n_blank), pad), 1.0)
        factor = threshold_factor(m - 1, 1e-2 / looks)
    else:
        factor = 0.0                                                       # one ramp: nothing to tell a spur from
    limit_db = 10.0 * np.log10(np.maximum(factor * noise, 1e-300))
    # the window's own skirt is coherent too: a spur has to stand 6 dB clear of the error-free response
    t = np.arange(cfg.n_samples) / cfg.rx.adc_fs_hz
    clean = np.abs(range_fft(np.exp(1j * TWOPI * cfg.beat_hz() * t), cfg.processing.window_range, pad, cfg.n_blank)) ** 2
    clean_db = np.roll(10.0 * np.log10(np.maximum(clean / clean.max(), 1e-300)), n_bins // 2 - int(np.argmax(clean)))
    in_band = np.abs(axis + cfg.target.range_m) < cfg.max_range_m          # either beat sign inside the IF band
    idx = [j for j in range(1, n_bins - 1)
           if far[j] and coh_db[j] > floor_db and coh_db[j] > limit_db[j] and coh_db[j] > clean_db[j] + 6.0
           and coh_db[j] > coh_db[j - 1] and coh_db[j] >= coh_db[j + 1]]
    idx.sort(key=lambda j: -coh_db[j])
    sel = far & in_band
    return {"ghosts": [(float(axis[j]), float(coh_db[j])) for j in idx[:n_max]], "chirps": m,
            "limit_dbc": float(np.median(limit_db[sel])) if (m > 1 and np.any(sel)) else float("-inf"),
            "noise": bool(chirp.noise)}


def nonlinearity_profile(cfg: RadarConfig, chirp: ChirpResult, k: int | None = None, pad: int | None = None) -> dict:
    """The range profile a point target gets from the chirp's frequency
    error alone: the beat phase perturbation ``psi(t) - psi(t - tau)`` of
    ramp ``k`` on the ADC grid, on the ideal beat tone, through the config's
    range window and FFT.  Returns the profile [dB rel. peak] on a range
    axis relative to the target, its -3 dB and Rayleigh widths in metres,
    the highest sidelobe and the integrated sidelobe ratio (power outside
    the mainlobe over the mainlobe's)."""
    k = chirp.n_chirps - 1 if k is None else k
    pad = cfg.processing.range_pad if pad is None else pad
    n = cfg.n_samples
    beat, dpsi = _ramp_beat(cfg, chirp, k)
    prof = power_db(range_fft(beat, cfg.processing.window_range, pad, cfg.n_blank))
    m = n * pad
    # centre the profile on the target so the lobe is contiguous; the axis is
    # the range offset from the peak bin
    i = int(np.argmax(prof))
    prof_rel = np.roll(prof, m // 2 - i) - prof[i]
    axis_rel = (np.arange(m) - m // 2) * (cfg.range_resolution_m / pad)
    rp = read_peak(axis_rel, prof_rel)
    # ISLR: mainlobe between the first nulls
    i0 = int(np.argmax(prof_rel))
    lo = i0
    while lo > 0 and prof_rel[lo - 1] <= prof_rel[lo]:
        lo -= 1
    hi = i0
    while hi < prof_rel.size - 1 and prof_rel[hi + 1] <= prof_rel[hi]:
        hi += 1
    p = 10.0 ** (prof_rel / 10.0)
    main = float(np.sum(p[lo:hi + 1]))
    side = float(np.sum(p) - main)
    return {"axis_m": axis_rel, "profile_db": prof_rel, "width_3db_m": rp["width_3db"],
            "width_rayleigh_m": rp["width_rayleigh"], "peak_sidelobe_db": rp["peak_sidelobe_db"],
            "islr_db": 10.0 * math.log10(max(side, 1e-300) / main), "ramp": k,
            "phase_rms_rad": float(np.std(dpsi)), "phase_peak_rad": float(np.max(np.abs(dpsi - dpsi.mean()))),
            "ghosts": ghost_targets(axis_rel, prof_rel, 15 * cfg.range_resolution_m)}


def ghost_targets(axis_m: np.ndarray, profile_db: np.ndarray, exclude_m: float, floor_db: float = -70.0,
                  n_max: int = 6) -> list[tuple[float, float]]:
    """Deterministic spurs of the chirp's frequency error as the range FFT
    shows them: the local maxima of the profile farther than ``exclude_m``
    from the target (the window's own sidelobes live inside) and above
    ``floor_db``, as ``(range offset [m], level [dBc])``, strongest first.
    A TDC quantisation ghost (cairn/chirp-engine.md) sits here at a fixed
    offset; the time engine finds the same one on its map.  Only a
    cycle-accurate curve can vouch for these (invariant #6)."""
    far = np.abs(axis_m) > exclude_m
    idx = [i for i in range(1, profile_db.size - 1)
           if far[i] and profile_db[i] > floor_db and profile_db[i] > profile_db[i - 1] and profile_db[i] >= profile_db[i + 1]]
    idx.sort(key=lambda i: -profile_db[i])
    return [(float(axis_m[i]), float(profile_db[i])) for i in idx[:n_max]]


def ideal_profile(cfg: RadarConfig, name: str | None = None) -> dict:
    """The same profile with no frequency error: the window's own lobe on the
    config's grid (what every nonlinearity profile is compared with)."""
    name = cfg.processing.window_range if name is None else name
    n, pad = cfg.n_samples, cfg.processing.range_pad
    bins, s = spectrum_db(range_window(name, n, cfg.n_blank), pad)
    axis = bins * cfg.range_resolution_m
    rp = read_peak(axis, s)
    return {"axis_m": axis, "profile_db": s, "width_3db_m": rp["width_3db"], "width_rayleigh_m": rp["width_rayleigh"],
            "peak_sidelobe_db": rp["peak_sidelobe_db"]}


def target_rows(cfg: RadarConfig, rc: RangeCorrelation, n_tx: int = 1, squeeze: tuple[float, float] = (0.0, 0.0),
                detail: dict | None = None) -> list[dict]:
    """One row per point target: its own budget, where it reads on the map,
    what moving during the frame costs it, and the masking by the others --
    the strongest interferer's response at this target's place (its
    range-Doppler response there, or its LO noise at the range offset
    through range correlation at its own tau, whichever is higher) relative
    to this target's own peak.  A target whose margin is negative sits
    under another's skirt.

    Every target is taken as it moves (``processing.moving.MovingTarget``):
    its peak is where the map shows it (``range_map_m``: the mid-frame range
    plus the Doppler's share of the beat; ``velocity_map_mps`` /
    ``doppler_folds``: the velocity folded into the unambiguous band) and
    lower than a standing target's by ``range_walk_loss_db``
    (``snr_cell_moving_db``, ``pd_moving``: the budget's with that loss;
    ``snr_cell_db`` and ``pd`` stay the budget's, a target that keeps its
    cell).  An interferer's response at another target's place is its own
    moving one, so a target walking through range cells lays its Doppler
    skirt on all of them, and the Doppler offset between two targets is the
    offset on the map however many times either velocity folds.

    The LO noise is the interferer's beat sideband with every order in
    (``beat_sideband``), not the first-order ``S_res / 2``: within a few
    bins of the tone the first order falls as f^2 while the in-band noise
    beating with itself stays, and in the tone's own range bin that is all
    there is -- so two targets in one range bin are separated by Doppler
    alone."""
    import dataclasses

    from ..processing.moving import MovingTarget

    n, m = cfg.n_samples, cfg.chirp.n_chirps // n_tx
    df = cfg.rx.adc_fs_hz / n
    enbw = enbw_bins(range_window(cfg.processing.window_range, n, cfg.n_blank)) * df
    cell_off = -coherent_gain_db(window(cfg.processing.window_doppler, m))
    rows, movers = [], []
    for t in cfg.targets:
        c = dataclasses.replace(cfg, target=t, extra_targets=())
        b = with_compression(link_budget(c), *squeeze)          # every echo is weak against the leakage: the same loss
        v_map, folds = cfg.velocity_on_map(t.velocity_mps)
        mv = MovingTarget(cfg, t.range_m, t.velocity_mps, n_tx)
        pk = mv.peak()
        movers.append(mv)
        snr = b.snr_cell_db - 10.0 * math.log10(n_tx)
        rows.append({"kind": t.kind, "range_m": t.range_m, "velocity_mps": t.velocity_mps, "angle_deg": t.angle_deg,
                     "velocity_map_mps": v_map, "doppler_folds": folds, "range_map_m": pk["range_map_m"],
                     "range_walk_m": cfg.range_walk_m(t.velocity_mps),
                     "range_walk_cells": cfg.range_walk_m(t.velocity_mps) / (C0 / (2.0 * cfg.band.sweep_hz)),
                     "range_walk_loss_db": pk["walk_loss_db"], "grid_loss_db": pk["grid_loss_db"],
                     "rcs_dbsm": b.rcs_dbsm, "rcs_source": b.inputs["rcs_dbsm"][1], "beat_hz": c.beat_hz(),
                     "doppler_hz": c.doppler_hz(), "ps_adc_dbm": b.ps_adc_dbm, "hpf_db": b.hpf_db,
                     "snr_cell_db": snr, "pd": float(pd_swerling0(snr, cfg.processing.cfar_pfa)),
                     "snr_cell_moving_db": snr - pk["walk_loss_db"],
                     "pd_moving": float(pd_swerling0(snr - pk["walk_loss_db"], cfg.processing.cfar_pfa)),
                     "in_if_band": bool(c.beat_hz() <= cfg.rx.if_bw_hz)})
    beat_map = np.array([mv.peak()["beat_map_hz"] for mv in movers])
    dop_map = np.array([mv.peak()["doppler_map_hz"] for mv in movers])
    several = len(rows) > 1
    # each target's response at every other one's place, and its beat sideband at its own round trip
    skirts = [mv.response_db(beat_map, dop_map) for mv in movers] if several else []
    sidebands = [beat_sideband(cfg, RangeCorrelation(rc.profile, cfg.tau_s(o["range_m"]))) for o in rows] if several else []
    if detail is not None:                                      # what scene_cfar goes on with
        detail.update({"sidebands": sidebands, "pn_dbm": np.full((len(rows), len(rows)), -np.inf)})
    for i, r in enumerate(rows):
        worst = None
        own = r["ps_adc_dbm"] - r["range_walk_loss_db"]         # this target's own peak, as it moves
        for j, o in enumerate(rows):
            if j == i:
                continue
            pn = float(sidebands[j].sidelobe_dbc(beat_map[i] - beat_map[j], enbw)) + cell_off
            # at the ADC, after the IF high-pass: the other target's window skirt is its own tone's (filtered at its
            # beat); its phase-noise skirt is noise at *this* target's beat, filtered where this target is
            via_window = o["ps_adc_dbm"] + float(skirts[j][i])
            via_pn = o["ps_adc_dbm"] + o["hpf_db"] + pn - r["hpf_db"]
            if detail is not None:
                detail["pn_dbm"][i, j] = via_pn
            lvl = max(via_window, via_pn) - own
            if worst is None or lvl > worst[1]:
                worst = (j, lvl, "window" if via_window >= via_pn else "phase noise")
        r["interferer"] = None if worst is None else worst[0]
        r["interference_dbc"] = None if worst is None else worst[1]          # the interferer's skirt at this cell rel. this target
        r["interference_kind"] = None if worst is None else worst[2]
        r["margin_db"] = None if worst is None else -worst[1]
        r["masked"] = bool(worst is not None and worst[1] > 0.0)
    return rows


def scene_cfar(cfg: RadarConfig, rc: RangeCorrelation | None = None, rows: list[dict] | None = None,
               detail: dict | None = None, stats: dict | None = None, squeeze: tuple[float, float] | None = None):
    """The table of targets under the map's CA-CFAR (``processing.scenecfar.SceneCfar``) and which row each of its
    entries is: ``(scene, row_indices)``, or ``(None, [])`` on a MIMO map (several looks: not done).

    Each target's tone is its ADC level less what the LO's residual noise takes out of the carrier at its own round
    trip; the noise in its cell is the thermal floor there, its own LO noise in the neighbouring bins (what
    ``snr_cell_local_db`` has for the primary target) and every other target's LO-noise skirt at its place.  Targets
    beyond the IF band are not on the map: they are left out, as sources too.

    Asked on its own (``scene_cfar(cfg)``) it is the report's table, row for row: the LO is ``frame_lo``'s varying
    part (the floor of a cell off the target's Doppler row; the whole LO's until 0.2.49) and the receiver is the one
    the TX leakage compresses (``leakage_squeeze``; ``squeeze=(0.0, 0.0)`` leaves it out)."""
    import dataclasses

    from ..processing.scenecfar import SceneCfar

    if cfg.mimo.n_virtual != 1:
        return None, []
    rc = frame_lo(cfg).rc_cell if rc is None else rc
    squeeze = leakage_squeeze(cfg) if squeeze is None else squeeze
    if rows is None:
        detail = {}
        rows = target_rows(cfg, rc, cfg.mimo.n_tx, squeeze, detail)
    stats = cfar_statistics(cfg) if stats is None else stats
    keep = [i for i, r in enumerate(rows) if r["in_if_band"]]
    if not keep:
        return None, []
    level, noise = [], []
    for i in keep:
        r, t = rows[i], cfg.targets[i]
        c = dataclasses.replace(cfg, target=t, extra_targets=())
        rc_i = RangeCorrelation(rc.profile, cfg.tau_s(t.range_m))
        sb = detail["sidebands"][i] if detail and detail.get("sidebands") else beat_sideband(cfg, rc_i)
        own_pn = pn_floor_local_cell(c, rc_i, sb=sb)             # rel. the tone at full gain
        parts = [r["ps_adc_dbm"] - r["snr_cell_db"]]
        if own_pn > 0.0:
            # the LO's noise does not scallop or walk with the tone: its level is against the tone at full gain
            # (until 0.2.47 it was lowered by the grid loss with the peak)
            parts.append(r["ps_adc_dbm"] + 10.0 * math.log10(own_pn))
        if detail and "pn_dbm" in detail:
            parts += [float(detail["pn_dbm"][i, j]) for j in keep if j != i and np.isfinite(detail["pn_dbm"][i, j])]
        level.append(r["ps_adc_dbm"] + sb.carrier_loss_db)
        noise.append(10.0 * math.log10(sum(10.0 ** (x / 10.0) for x in parts)))
    scene = SceneCfar(cfg, [(rows[i]["range_m"], rows[i]["velocity_mps"]) for i in keep], level, noise, stats)
    return scene, keep


def angle_metrics(cfg: RadarConfig, snr_cell_db: float, snr_chirp_db: float | None = None,
                  range_scalloping_db: float = 0.0) -> dict:
    """The virtual array's angle resolution, accuracy bound and biases for
    the primary target (empty for one TX, one RX).  With ``snr_chirp_db``
    (one chirp's range bin on one receiver) the estimator's own expected
    scatter and what separates it from the bound are added
    (``VirtualArray.angle_error_budget``)."""
    m = cfg.mimo
    if m.n_virtual < 2:
        return {}
    va = VirtualArray(cfg)
    th = cfg.target.angle_deg
    fd = cfg.doppler_hz()
    snr_el = snr_cell_db - 10.0 * math.log10(m.n_tx)               # one TX block's Doppler FFT per virtual element
    est = va.estimate(va.snapshot(th, fd, coupled=True), fd)
    sq = va.sweep_squint(th)
    budget = va.angle_error_budget(snr_chirp_db, th, fd, range_scalloping_db) if snr_chirp_db is not None else {}
    c_db = 10.0 * math.log10(va.coupling_power(th))
    # one look of the map: the element's cell SNR as processed, with what the coupling does to the echo on it
    look = {"coupling_power_db": c_db, **({"snr_look_db": budget["snr_element_cell_db"] + c_db} if budget else {})}
    return {"n_virtual": va.n, "filled": va.filled, "aperture_m": va.aperture_m, "beamwidth_deg": va.beamwidth_deg(th),
            "crlb_sigma_deg": va.crlb_sigma_deg(snr_el, th), "snr_element_db": snr_el,
            "theta_est_deg": est["theta_deg"], "peak_sidelobe_db": est["peak_sidelobe_db"],
            "coupling_bias_deg": va.coupling_bias_deg(th), "tdm_bias_uncompensated_deg": va.tdm_bias_deg(th, fd),
            "coupling_source": m.coupling.source, "coupling_calibrated": m.coupling.calibrated,
            "coupling_max_offdiag_db": (va.coupling.max_offdiag_db() if va.coupling is not None else None),
            "max_velocity_mps": cfg.max_velocity_mps, **sq, **budget, **look}


def hpf_map_shift_db(cfg: RadarConfig, range_m: float) -> float:
    """What the IF high-pass adds to the level of a line at ``range_m``
    relative to the target's peak [dB]; 0 without the filter.  The levels in
    dBc (ghost targets, the phase-noise floor) are those of the beat signal
    ahead of the filter; the line and the target then pass it at their own
    beats, so on the map the line stands ``A(f_target) - A(f_line)`` higher
    -- lower when it sits nearer than the target.  A range under zero folds
    to its mirror, and no line sits closer to DC than one range bin."""
    if cfg.rx.hpf_corner_hz <= 0.0:
        return 0.0
    f = max(abs(cfg.slope_hz_per_s * cfg.tau_s(range_m)), 1.0 / cfg.chirp.duration_s)
    return (hpf_attenuation_db(cfg.beat_hz(), cfg.rx.hpf_corner_hz, cfg.rx.hpf_order)
            - hpf_attenuation_db(f, cfg.rx.hpf_corner_hz, cfg.rx.hpf_order))


def hpf_noise_shift_db(cfg: RadarConfig, budget: LinkBudget, range_m: float) -> float:
    """The noise floor at the beat of ``range_m`` over the floor at the
    target's beat [dB]; 0 without the IF high-pass.  The thermal noise takes
    the filter's |H(f)|^2 at each beat, the ADC's quantisation noise none of
    it: nearer than the corner the floor falls only as far as the
    quantisation noise, farther out it rises by what the target's beat lost."""
    if cfg.rx.hpf_corner_hz <= 0.0:
        return 0.0
    f = max(abs(cfg.slope_hz_per_s * cfg.tau_s(range_m)), 1.0 / cfg.chirp.duration_s)
    thermal_flat = 10.0 ** ((budget.n0_thermal_adc_dbm_hz + budget.hpf_db) / 10.0)       # ahead of the filter
    quant = 10.0 ** (budget.n0_quant_adc_dbm_hz / 10.0)
    h2 = 10.0 ** (-hpf_attenuation_db(f, cfg.rx.hpf_corner_hz, cfg.rx.hpf_order) / 10.0)
    return 10.0 * math.log10((thermal_flat * h2 + quant) / 10.0 ** (budget.n0_total_adc_dbm_hz / 10.0))


def cfar_detection(cfg: RadarConfig, res: "StatResult", rc: RangeCorrelation | None = None) -> dict:
    """What the map's CA-CFAR does with what is really on it: the primary
    target's detection probability at its processed per-look SNR (the
    threshold's fluctuation and the target's own leak into its training
    cells included), the SNR a Pd of 0.9 takes and the loss against a known
    noise level, and the deterministic spurs of the chirp -- every listed
    ghost target as a steady target at ``SNR + level``, its Pd, and their
    sum over the ghosts in view: the detections per frame that are neither
    targets nor noise.  With the IF high-pass on a ghost is where the map
    shows it: ``level_map_dbc`` is its level against the target's peak after
    both passed the filter at their own beats, and its SNR is taken against
    the noise at its own beat (``noise_shift_db`` over the target's)."""
    cf = res.cfar
    k = cf["n_looks"]
    # the CFAR's training cells are the target's neighbours: its SNR against the noise where it sits
    snr_look = res.angle["snr_look_db"] if k > 1 and res.angle else res.extras["snr_cell_local_db"]
    out = {"snr_look_db": snr_look, "pd_target": float(cfar_pd(snr_look, cf)[0]), "snr_pd90_db": cfar_snr_for_pd(0.9, cf)}
    if rc is None:
        rc = RangeCorrelation(LOProfile.from_config(cfg).varying((res.extras.get("pattern") or {}).get("share", 0.0)), cfg.tau_s())
    sb = beat_sideband(cfg, rc)
    on_grid = 10.0 ** (res.extras.get("grid_loss_db", 0.0) / 10.0)        # the LO's noise against the peak the map shows
    if k == 1:
        out["cfar_loss_db"] = out["snr_pd90_db"] - snr_for_pd(0.9, cfg.processing.cfar_pfa)
    rows = []
    for off, lvl in res.nonlinearity.get("ghosts") or []:
        r = cfg.target.range_m + off
        # where the map shows it, over the floor where it sits: the target's own floor moved to the ghost's beat,
        # plus the target's LO-noise sideband at the ghost's offset (both relative to the target's peak)
        on_map, shift = lvl + hpf_map_shift_db(cfg, r), hpf_noise_shift_db(cfg, res.budget, r)
        pn_here = pn_floor_local_cell(cfg, rc, r, sb) * on_grid
        floor = 10.0 * math.log10(10.0 ** ((shift - snr_look) / 10.0) + pn_here)
        snr = on_map - floor
        rows.append({"offset_m": off, "range_m": r, "level_dbc": lvl, "level_map_dbc": on_map, "floor_dbc": floor,
                     "noise_shift_db": shift, "pn_floor_dbc": 10.0 * math.log10(max(pn_here, 1e-300)),
                     "snr_db": snr, "pd": float(cfar_pd(snr, cf)[0]), "in_view": bool(0.0 < r < cfg.max_range_m)})
    out["ghosts"] = rows
    out["ghost_detections_per_frame"] = float(sum(g["pd"] for g in rows if g["in_view"]))
    out["ghosts_vouched"] = bool(res.nonlinearity.get("ghosts_vouched", False))
    return out


def range_at_pd(cfg: RadarConfig, cfar: dict, pd: float = 0.9) -> dict:
    """How far the configured target can be and still be detected with
    probability ``pd`` (the report's ``detection.range_at_pd``): the range
    at which the SNR of one look falls to what the map's CA-CFAR needs for
    it (``link.detection_range_m``), the IF band's own range, and which of
    the two is the nearer -- the one that limits the radar."""
    need = cfar["snr_pd90_db"] if pd == 0.9 else cfar_snr_for_pd(pd, cfar)
    by_snr, by_if = detection_range_m(cfg, need), cfg.max_range_m
    return {"pd": pd, "pfa": cfg.processing.cfar_pfa, "n_looks": cfar["n_looks"], "snr_required_db": need,
            "criterion": "the SNR of one look meets what the map's CA-CFAR needs for this Pd (cfar.snr_pd90_db: its threshold's "
                         "fluctuation and the target's own leak into its training cells included)",
            "snr_limited_range_m": by_snr, "if_band_range_m": by_if, "range_m": min(by_snr, by_if),
            "limited_by": "if_band" if by_if < by_snr else "snr",
            "not_included": ["scalloping at a particular range", "the LO's noise floor", "mutual coupling",
                             "the receiver's compression by the TX leakage"]}


def hpf_floor_tilt(cfg: RadarConfig, budget: LinkBudget) -> float:
    """The map-wide mean noise floor over the floor at the target's beat
    (linear; 1 without the IF high-pass).  The filter shapes the thermal
    noise across range, |H(f)|^2 of it per bin, and leaves the ADC's
    quantisation noise flat; the time engine reads its floor as the mean
    over the IF band outside the target's neighbourhood (``_process_frame``:
    the same columns here), the budget quotes the noise where the target is."""
    if cfg.rx.hpf_corner_hz <= 0.0:
        return 1.0
    n_r = cfg.n_samples * cfg.processing.range_pad
    half = n_r // 2
    n_if = int(cfg.rx.if_bw_hz * cfg.chirp.duration_s * cfg.processing.range_pad)
    cols = np.arange(min(n_if, half))
    df = cfg.rx.adc_fs_hz / n_r
    keep = np.abs(cols - int(round(cfg.beat_hz() / df))) > max(8, half // 16)
    h2 = hpf_response(cols[keep] * df, cfg.rx.hpf_corner_hz, cfg.rx.hpf_order) ** 2
    thermal_flat = 10.0 ** ((budget.n0_thermal_adc_dbm_hz + budget.hpf_db) / 10.0)       # ahead of the filter
    quant = 10.0 ** (budget.n0_quant_adc_dbm_hz / 10.0)
    return float((thermal_flat * np.mean(h2) + quant) / 10.0 ** (budget.n0_total_adc_dbm_hz / 10.0))


def run_statistical(cfg: RadarConfig, chirp: ChirpResult | None = None) -> StatResult:
    budget = link_budget(cfg)
    # the TX leakage drives the receiver's compression stages (link/compression.py): a weak echo loses gain
    # and the thermal noise less of its power -- every SNR below is the compressed receiver's
    leak = leakage_budget(cfg, budget)
    squeeze = (leak.compression_signal_db, leak.compression_noise_db) if leak is not None else (0.0, 0.0)       # leakage_squeeze(cfg)
    budget = with_compression(budget, *squeeze)
    n = cfg.n_samples
    fs = cfg.rx.adc_fs_hz
    beat = cfg.beat_hz()
    fd = cfg.doppler_hz()
    # the LO as this frame's map sees it: the whole spectrum, and the part of it that differs chirp to chirp
    lo = frame_lo(cfg, chirp)
    prof, rc, rc_cell, pattern, chirp, live, live_spec = lo.profile, lo.rc, lo.rc_cell, lo.pattern, lo.chirp, lo.live, lo.live_spec
    f1, f2 = 1.0 / cfg.chirp.duration_s, cfg.rx.if_bw_hz
    res = StatResult(
        budget=budget, beat_hz=beat, doppler_hz=fd, range_bin=beat / (fs / n), doppler_bin=fd * cfg.chirp.pri_s * cfg.chirp.n_chirps,
        snr_cell_db=budget.snr_cell_db, snr_chirp_db=budget.snr_chirp_db,
        pd=float(pd_swerling0(budget.snr_cell_db, cfg.processing.cfar_pfa)),
        range_res_rect_m=cfg.range_resolution_m,
        range_res_m=mainlobe_width_bins(cfg.processing.window_range, n, -3.0, cfg.processing.range_pad, cfg.n_blank) * cfg.range_resolution_m,
        range_res_rayleigh_m=mainlobe_width_bins(cfg.processing.window_range, n, 20.0 * math.log10(2.0 / math.pi),
                                                 cfg.processing.range_pad, cfg.n_blank) * cfg.range_resolution_m,
        velocity_res_mps=cfg.velocity_resolution_mps,
        window_sidelobe_db=peak_sidelobe_db(cfg.processing.window_range, n, cfg.processing.range_pad, cfg.n_blank),
        pn_floor=pn_floor_table(cfg, rc=rc, rc_cell=rc_cell), pn_rms_rad=rc.rms_residual_rad(f1, f2),
        lo_rms_rad=prof.rms_phase_rad(f1, f2))
    sc_r, sc_d = scalloping_loss_db(cfg)
    res.extras["scalloping_range_db"] = sc_r                    # a standing target at the config's range: descriptors
    res.extras["scalloping_doppler_db"] = sc_d
    # the target as it moves during the frame: its strongest cell on the grid reads this much under the budget's SNR --
    # the scalloping at where it really reads plus what walking through range cells costs (until 0.2.41 the two
    # scalloping terms above, a target that stays where the config puts it: 3.7 dB short at 5 cells of walk)
    from ..processing.moving import MovingTarget

    moving = MovingTarget(cfg, cfg.target.range_m, cfg.target.velocity_mps).peak()
    res.extras["range_walk_loss_db"] = moving["walk_loss_db"]
    res.extras["grid_loss_db"] = moving["grid_loss_db"]
    res.extras["range_map_m"] = moving["range_map_m"]
    res.extras["snr_cell_on_grid_db"] = budget.snr_cell_db - moving["grid_loss_db"]
    # what a map-wide noise estimate sees: the thermal floor plus the LO's
    # residual noise averaged over the band (outside the target's own lobe).
    # Both against the peak the map shows: the LO's noise does not scallop
    # or walk with the tone, so against a peak that reads ``grid_loss_db``
    # low it stands that much higher (until 0.2.47 it was taken against the
    # tone at full gain and added to a thermal floor taken against the peak)
    on_grid = 10.0 ** (moving["grid_loss_db"] / 10.0)
    pn_cell = pn_floor_mean_cell(cfg, rc_cell, 25.0 * cfg.range_resolution_m) * on_grid
    res.extras["pattern"] = pattern
    res.extras["pn_cell_pattern_db"] = (10.0 * math.log10(max(pn_cell / on_grid, 1e-300) / max(
        pn_floor_mean_cell(cfg, rc, 25.0 * cfg.range_resolution_m), 1e-300)) if rc_cell is not rc else 0.0)
    thermal_cell = 10.0 ** (-res.extras["snr_cell_on_grid_db"] / 10.0)
    res.extras["pn_cell_mean_dbc"] = 10.0 * math.log10(max(pn_cell, 1e-300))
    # the beat tone's coherent part is exp(-sigma^2 / 2) of its amplitude: the
    # residual LO noise over the whole receive band (to the envelope grid's
    # Nyquist, the time engine's reach) takes that much out of the peak
    sb = beat_sideband(cfg, rc)
    res.extras["pn_carrier_loss_db"] = sb.carrier_loss_db
    res.extras["pn_residual_total_rad"] = math.sqrt(sb.sigma2)
    # with the IF high-pass on the thermal floor is no longer flat: a map-wide estimate (the time engine's) averages
    # it over the band, the CFAR sees it where the target is.  Both are kept; without the filter they are one number.
    tilt = hpf_floor_tilt(cfg, budget)
    res.extras["hpf_floor_tilt_db"] = 10.0 * math.log10(tilt)
    pn_local = pn_floor_local_cell(cfg, rc_cell) * on_grid
    res.extras["pn_cell_local_dbc"] = 10.0 * math.log10(max(pn_local, 1e-300))
    res.extras["snr_cell_local_db"] = (-10.0 * math.log10(thermal_cell + pn_local)
                                       + res.extras["pn_carrier_loss_db"])
    res.extras["snr_cell_expected_db"] = (-10.0 * math.log10(thermal_cell * tilt + pn_cell)
                                          + res.extras["pn_carrier_loss_db"])
    detail: dict = {}
    res.targets = target_rows(cfg, rc_cell, cfg.mimo.n_tx, squeeze, detail)
    res.angle = angle_metrics(cfg, budget.snr_cell_db, budget.snr_chirp_db, sc_r)
    res.leakage = leak
    res.extras["leakage_need"] = leakage_need(cfg) if leak is not None else None
    res.cfar = cfar_statistics(cfg)
    # each target under that CFAR with the rest of the table on the map (None: several looks, or beyond the IF band)
    scene, kept = scene_cfar(cfg, rc_cell, res.targets, detail, res.cfar)
    for r in res.targets:
        r["cfar"] = None
    for k, i in enumerate(kept):
        res.targets[i]["cfar"] = scene.row(k)
    if cfg.mimo.n_tx > 1:
        res.extras["snr_cell_per_tx_db"] = budget.snr_cell_db - 10.0 * math.log10(cfg.mimo.n_tx)
    res.extras["max_range_m"] = cfg.max_range_m
    res.extras["max_velocity_mps"] = cfg.max_velocity_mps
    res.extras["in_if_band"] = bool(beat <= cfg.rx.if_bw_hz)
    res.extras["lo_source"] = prof.source
    res.extras["lo_notes"] = list(prof.notes)
    res.extras["lo_parked"] = parked_lo(cfg)
    res.extras["range_axis_m"] = range_axis_m(cfg, n)[: n // 2]
    res.extras["velocity_axis_mps"] = velocity_axis_mps(cfg, cfg.chirp.n_chirps)
    if chirp is not None and chirp.engine != "ideal":
        k = chirp.n_chirps - 1
        res.chirp = {**chirp.metrics(k), "engine": chirp.engine, "dp_gain_used": chirp.dp_gain_used,
                     "ui_per_ref_cycle_p99": chirp.ui_per_ref_cycle_p99, "dco_dev_frac_p99": chirp.dco_dev_frac_p99,
                     "vouches_for_spurs": chirp.vouches_for_spurs,
                     "dp_cal_passes": [p["eps_hat"] for p in chirp.dp_cal_passes], "notes": list(chirp.notes)}
        nl = nonlinearity_profile(cfg, chirp, k)
        res.nonlinearity = {key: nl[key] for key in ("width_3db_m", "width_rayleigh_m", "peak_sidelobe_db", "islr_db",
                                                      "phase_rms_rad", "phase_peak_rad", "ramp", "ghosts")}
        res.nonlinearity["engine"] = chirp.engine
        res.nonlinearity["ghosts_vouched"] = chirp.vouches_for_spurs
        # the single quiet ramp's list is the undithered pattern; what a frame sees is what stays coherent
        # over its ramps with the loop's noise on (the TDC's jitter dithers the quantisation)
        res.nonlinearity["ghosts_quiet"] = res.nonlinearity["ghosts"]
        dithered = chirp.engine == "event" and cfg.lo.tdc_dither_lsb > 0.0
        if dithered:
            # the subtractive TDC dither is the loop's, on with the noise off too: a noise-off ramp is then one
            # draw of noise, not a pattern.  The undithered pattern -- what the dither is there to break up --
            # is the same loop's with the dither off
            bare = ChirpEngine(apply_overrides(cfg, {"lo.tdc_dither_lsb": 0.0, "lo.tdc_dither_gain_error": 0.0})).run(
                noise=False, n_chirps=min(3, cfg.chirp.n_chirps))
            res.nonlinearity["ghosts_quiet"] = nonlinearity_profile(cfg, bare, bare.n_chirps - 1)["ghosts"]
        # ... when the LO is the loop itself.  Under a noise file the chirp generator runs with its own noise off
        # (the noise is the file's): without the subtractive dither nothing is known to dither its TDC and the
        # undithered list stands; with it the frame's coherent spurs are read off the noise-off, dithered ramps
        if chirp.engine == "event" and (chirp.noise or cfg.lo.profile is None or dithered):
            cs = coherent_spurs(cfg, live, spec=live_spec)
            res.nonlinearity.update({"ghosts": cs["ghosts"], "ghost_chirps": cs["chirps"], "ghost_limit_dbc": cs["limit_dbc"],
                                     "tdc_jitter_s": cfg.lo_value("tdc_jitter_s")[0], "tdc_res_s": cfg.lo_value("tdc_res_s")[0]})
            if dithered:
                res.nonlinearity.update({"tdc_dither_lsb": cfg.lo.tdc_dither_lsb, "ghost_noise_on": bool(live.noise)})
        res.extras["nonlinearity_profile"] = (nl["axis_m"], nl["profile_db"])
    res.cfar.update(cfar_detection(cfg, res, rc_cell))
    res.extras["range_at_pd"] = range_at_pd(cfg, res.cfar)
    # the chirp's occupied band as its LO made it (47 CFR 2.1049, FCC 23-35 para. 62): reported with the check, which
    # still judges the tiers on the commanded sweep -- the wider of the two for a linear sweep (link/occupied.py)
    occ = chirp_occupied_band(cfg, chirp)
    comp = compliance_check(cfg, occupied_band_hz=(occ["lo_hz"], occ["hi_hz"]))
    res.compliance = comp.as_dict()
    res.compliance["occupied_band"] = occ
    if comp.eirp_cap_dbm is not None:
        # the same budget at the governing tier's limit: EIRP = min(configured, limit), nothing else changed
        # (the leakage and the compression it causes are the configured transmitter's)
        res.budget_capped = with_compression(link_budget(cfg, eirp_cap_dbm=comp.eirp_cap_dbm), *squeeze)
        res.compliance["snr_cell_capped_db"] = res.budget_capped.snr_cell_db
        res.compliance["snr_cell_configured_db"] = budget.snr_cell_db
    return res


__all__ = ["StatResult", "run_statistical", "pn_floor_table", "nonlinearity_profile", "ideal_profile", "ghost_targets",
           "target_rows", "angle_metrics",
           "rd_cell_pn_offset_db", "scalloping_loss_db", "pn_floor_mean_cell", "beat_sideband", "REPORT_OFFSETS_M"]
