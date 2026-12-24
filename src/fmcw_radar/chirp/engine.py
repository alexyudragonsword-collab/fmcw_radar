"""The chirp generator: a frequency ramp through the vendored two-point ADPLL (invariant #4).

A linear FM chirp is the two-point modulator fed a ramp.  The ramp at the DCO
sweeps ``sweep / mult`` around ``center / mult``; ``mult`` restores the
carrier.  The chirp's frequency error -- what makes a point target's range
response wider than ``c / 2B`` and puts sidelobes on it -- comes from the
loop's own response to that ramp, and from nothing else:

``engine: event``
    polar_tx's cycle-accurate ADPLL (``ADPLL.simulate(mod_freq=...)``, one
    step per reference cycle): the loop settling after each flyback (a
    frequency step of ``-B/N`` through the direct point, ``eps B/N`` of it
    left for the loop when the two-point gains mismatch by ``eps``), the
    TDC's and the DCO's quantisation through the loop, and with
    ``noise=True`` the phase noise.  Its ``freq_out`` *is* the instantaneous
    frequency error curve.  The only engine a spur or quantisation claim may
    come from (invariant #6).
``engine: response``
    polar_tx's linearised z-domain composite ``H_tp = h + g (1 - h)`` on the
    commanded phase: the mismatch transient alone, no quantisation.  The
    reference the event engine is checked against, and a fast path.
``engine: ideal``
    no error: the reference the resolution acceptance is measured against.

Validity.  Until polar_tx a6c65f0 its event engine was declared valid only
while the phase advances much less than one UI per reference cycle (the
``ui_per_ref_cycle`` number, DCO-cycle deviation per reference cycle).  A
chirp reads 5 UI per cycle on the 60 GHz default (495 %, measured) and the
engine tracks it cycle by cycle against the linearised one
(tests/test_chirp.py), which is what this library reported upstream
(polar_tx#19).  The answer: the advance was never the limit.  The
counter-assisted ADPLL counts whole DCO cycles and reads only the fraction
with the TDC, so what it needs is a TDC that spans one DCO period;
polar_tx's one failing preset had a quarter of one.  ``ADPLLTwoPoint`` now
refuses such a TDC and the advance is a description of the modulation
(:attr:`ChirpResult.ui_per_ref_cycle_p99`), nothing more.

What a ramp does cost is in :attr:`ChirpResult.dco_dev_frac_p99`: the
vendored TDC turns its code into a fraction of a cycle with the *nominal*
DCO period, and the ramp takes the DCO ``B / 2N f_dco`` away from it (3.3 %
on the default), so every reading is off by ``fraction x df/f``.  Measured
on the default ramp by normalising with the actual period instead (a
scratch edit, not shipped): frequency error 514 -> 498 kHz RMS at the
carrier, the strongest quiet ghost -45.7 -> -48.1 dBc.  A real ADPLL
normalising by a fixed period has the same term, so it stays as modelled;
cairn/chirp-engine.md has the numbers and ROADMAP the open question (the
vendored TDC-period calibrator).

The analytic quadratic (``quadratic_reference``) is a *reference group*
only: a frequency error of the same RMS shaped ``a (t/T - 1/2)^2``, for
example 02 to show what an assumed term misses.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

import numpy as np

from ..config.schema import RadarConfig
from ..lo import build_adpll
from ..vendor.polartx.phasemod import ADPLLTwoPoint
from .dp_cal import ChirpFlybackLMS, offline_dp_gain

TWOPI = 2.0 * np.pi


@dataclass
class ChirpResult:
    """The chirp train as the LO made it, on the reference-cycle grid."""

    engine: str                         # event | response | ideal
    fref_hz: float
    n_chirps: int
    n_ramp: int                         # reference cycles per ramp
    n_idle: int                         # reference cycles of flyback between ramps
    mult: int
    f_cmd_dco_hz: np.ndarray            # commanded DCO deviation from its centre [Hz], whole train
    f_err_dco_hz: np.ndarray            # instantaneous DCO frequency error [Hz], whole train
    dp_gain_used: float                 # direct-path gain the engine ran with (after calibration)
    dp_cal_trace: np.ndarray | None = None
    dp_cal_passes: list[dict] = field(default_factory=list)
    ui_per_ref_cycle_p99: float = 0.0   # DCO cycles of phase advance per reference cycle [UI]: a description of the
                                        # ramp, not a validity limit (polar_tx#19)
    dco_dev_frac_p99: float = 0.0       # |DCO deviation| / DCO centre: the error of a TDC normalised by the nominal
                                        # period is the fraction read times this
    cpu_s: float = 0.0
    vouches_for_spurs: bool = False     # invariant #6: only the cycle-accurate engine does
    note: str = ""
    noise: bool = False                 # the loop's noise sources were on
    osc_phase_dco_rad: np.ndarray | None = None   # the DCO's own phase noise along the train [rad at the DCO]: what
                                                  # ``f_err_dco_hz`` (the tuning word's frequency) does not carry
    notes: tuple = ()                   # the loop's own caveats about this run (pllsim's ``SimResult.notes``): e.g. that
                                        # the TDC's quantisation follows the ramp when it is not dithered enough
    tdc_dither_lsb: float = 0.0         # the subtractive TDC dither the loop ran with [LSB]; it is on with the noise off too

    # ---------------------------------------------------------------- views
    @property
    def pri_cycles(self) -> int:
        return self.n_ramp + self.n_idle

    def ramp(self, k: int) -> np.ndarray:
        """The frequency error [Hz] at the DCO over ramp ``k``."""
        i0 = k * self.pri_cycles
        return self.f_err_dco_hz[i0:i0 + self.n_ramp]

    def ramp_carrier(self, k: int) -> np.ndarray:
        """The same at the carrier (x mult)."""
        return self.mult * self.ramp(k)

    @property
    def t_ramp_s(self) -> np.ndarray:
        return np.arange(self.n_ramp) / self.fref_hz

    def phase_err_carrier_rad(self) -> np.ndarray:
        """The carrier phase error [rad] along the whole train (cumulative sum
        of the frequency error, one reference period per cycle), the quantity
        the time engine interpolates at ``t`` and ``t - tau``.  With the
        loop's noise on, the DCO's own phase noise is added: the frequency
        error is the tuning word's, which only carries the loop's *reaction*
        to that noise -- integrated alone it reads 45 dB too much phase
        noise at 30 kHz (cairn/chirp-engine.md)."""
        psi = TWOPI * self.mult * np.cumsum(self.f_err_dco_hz) / self.fref_hz
        if self.osc_phase_dco_rad is not None:
            psi = psi + self.mult * self.osc_phase_dco_rad
        return psi

    @property
    def lo_noise_in_curve(self) -> str:
        """What of the LO's noise the error curve already is, so the time
        engine does not synthesise it again from the profile: ``all`` the
        loop does as its record at the reference instants holds it
        (cycle-accurate engine, noise on: ``LOProfile.in_record``),
        ``quantisation`` (cycle-accurate engine, noise off: the TDC's and
        the DCO's quantisation as the deterministic pattern they are on a
        ramp -- or, with the subtractive TDC dither on, as the noise the
        dither makes of them, with what its subtraction leaves:
        ``lo.CURVE_TERMS``), ``none`` (ideal, or the linearised engine without noise), or
        ``unverified`` (the linearised engine with its noise on)."""
        if self.engine == "event":
            return "all" if self.noise else "quantisation"
        if self.engine == "response" and self.noise:
            return "unverified"
        return "none"

    def metrics(self, k: int | None = None) -> dict:
        """Peak / RMS frequency error at the carrier and the settling time of
        ramp ``k`` (the last one by default): the time after which the error
        stays within a band of 2 % of the flyback step or five times the
        floor's RMS (the last fifth of the ramp), whichever is wider."""
        k = self.n_chirps - 1 if k is None else k
        e = self.ramp_carrier(k)
        n = e.size
        tail = e[-max(n // 5, 2):]
        floor = float(np.std(tail))
        step = self.mult * (self.f_cmd_dco_hz[k * self.pri_cycles] - self.f_cmd_dco_hz[k * self.pri_cycles - 1]
                            if k > 0 else self.f_cmd_dco_hz[0])
        initial = float(abs(e[0] - np.mean(tail)))       # what the loop has to settle out
        band = max(0.02 * initial, 5.0 * floor, 1e-9)
        out = np.where(np.abs(e - np.mean(tail)) > band)[0]
        settle = (out.max() + 1) / self.fref_hz if out.size else 0.0
        return {"peak_hz": float(np.max(np.abs(e))), "rms_hz": float(np.std(e)), "mean_hz": float(np.mean(e)),
                "floor_rms_hz": floor, "initial_error_hz": initial, "settle_s": float(settle),
                "settle_band_hz": float(band), "flyback_step_hz": float(step)}


def command_train(cfg: RadarConfig, n_chirps: int | None = None) -> tuple[np.ndarray, int, int]:
    """The DCO frequency command of a train on the reference grid:
    ``n_chirps`` (the frame's when ``None``) sawtooth ramps of ``n_ramp``
    cycles from ``-B/2N`` to ``+B/2N`` with ``n_idle`` cycles at the start
    frequency between them."""
    n_ramp, n_idle = cfg.n_ref_cycles, cfg.n_idle_cycles
    dev = cfg.dco_sweep_hz
    ramp = -0.5 * dev + dev * np.arange(n_ramp) / n_ramp
    one = np.concatenate([ramp, np.full(n_idle, -0.5 * dev)])
    return np.tile(one, cfg.chirp.n_chirps if n_chirps is None else n_chirps), n_ramp, n_idle


def ui_per_ref_cycle_p99(f_cmd_dco: np.ndarray, fref: float) -> float:
    """DCO deviation per reference cycle [UI] (polar_tx's ``ui_per_ref_cycle_p99``: a
    description of the modulation since polar_tx a6c65f0, not a validity limit)."""
    ui = np.abs(f_cmd_dco) / fref
    return float(np.percentile(ui, 99)) if ui.size else 0.0


def quadratic_reference(cfg: RadarConfig, rms_hz: float, n_chirps: int | None = None) -> ChirpResult:
    """A *reference group* (invariant #4 forbids it as a model): the frequency
    error ``a (t/T - 1/2)^2`` with its mean removed, scaled to ``rms_hz`` at
    the DCO, repeated on every ramp."""
    nc = cfg.chirp.n_chirps if n_chirps is None else n_chirps
    f_cmd, n_ramp, n_idle = command_train(cfg, nc)
    x = (np.arange(n_ramp) + 0.5) / n_ramp - 0.5
    q = x * x - np.mean(x * x)
    q = q / np.std(q) * rms_hz
    one = np.concatenate([q, np.zeros(n_idle)])
    err = np.tile(one, nc)
    return ChirpResult("quadratic", cfg.lo.fref_hz, nc, n_ramp, n_idle, cfg.lo_mult, f_cmd[:err.size], err,
                       cfg.lo.dp_gain, note="analytic quadratic reference group: not a loop result")


class ChirpEngine:
    """Build the chirp train of a config with the engine it names."""

    def __init__(self, cfg: RadarConfig):
        self.cfg = cfg
        self.pll = build_adpll(cfg)

    def run(self, *, noise: bool = False, seed: int | None = None, n_chirps: int | None = None) -> ChirpResult:
        cfg = self.cfg
        seed = cfg.sim.seed if seed is None else seed
        nc = cfg.chirp.n_chirps if n_chirps is None else n_chirps
        # as many ramps as asked for: more than the frame's is a caller's choice (the spur search wants five at least),
        # and until 0.2.47 the train stopped at the frame's while the result still said ``nc``
        f_cmd, n_ramp, n_idle = command_train(cfg, nc)
        ui99 = ui_per_ref_cycle_p99(f_cmd, cfg.lo.fref_hz)
        t0 = time.time()
        if cfg.lo.engine == "ideal":
            res = ChirpResult("ideal", cfg.lo.fref_hz, nc, n_ramp, n_idle, cfg.lo_mult, f_cmd, np.zeros_like(f_cmd),
                              cfg.lo.dp_gain, ui_per_ref_cycle_p99=ui99, note="no frequency error (reference)")
        elif cfg.lo.engine == "response":
            res = self._response(f_cmd, nc, n_ramp, n_idle, noise, seed, ui99)
        else:
            res = self._event(f_cmd, nc, n_ramp, n_idle, noise, seed, ui99)
        res.cpu_s = time.time() - t0
        res.dco_dev_frac_p99 = float(np.percentile(np.abs(f_cmd), 99)) / float(self.pll.cfg.fout) if f_cmd.size else 0.0
        return res

    # ------------------------------------------------------------ response
    def _modulator(self, dp_gain: float, mode: str) -> ADPLLTwoPoint:
        return ADPLLTwoPoint(self.pll, dp_gain=dp_gain, mode=mode, settle_cycles=self.cfg.lo.settle_cycles)

    def _response(self, f_cmd, nc, n_ramp, n_idle, noise, seed, ui99) -> ChirpResult:
        cfg = self.cfg
        fref = cfg.lo.fref_hz
        dp_gain, passes = self._calibrate_offline(f_cmd[:n_ramp + n_idle], "response")
        pm = self._modulator(dp_gain, "response")
        phase_cmd = TWOPI * np.cumsum(f_cmd) / fref
        out = pm.modulate(phase_cmd, fref, noise=noise, seed=seed).phase_out
        f_err = np.diff(out - phase_cmd, prepend=0.0) * fref / TWOPI
        return ChirpResult("response", fref, nc, n_ramp, n_idle, cfg.lo_mult, f_cmd, f_err, dp_gain,
                           dp_cal_passes=passes, ui_per_ref_cycle_p99=ui99,
                           note="linearised engine: cannot vouch for spurs or quantisation", noise=bool(noise))

    # --------------------------------------------------------------- event
    def _simulate(self, f_cmd, dp_gain, noise, seed, dp_cal=None):
        settle = self.cfg.lo.settle_cycles
        seq = np.concatenate([np.zeros(settle), f_cmd, np.zeros(2)])
        sim = self.pll.simulate(seq.size, noise=noise, seed=seed, mod_freq=seq, mod_dp_gain=dp_gain, dp_cal=dp_cal)
        f_err = sim.freq_out[settle:settle + f_cmd.size] - (self.pll.cfg.fout + f_cmd)
        return f_err, sim

    def _osc_phase(self, sim, f_cmd: np.ndarray, f_err: np.ndarray) -> np.ndarray:
        """The DCO's own phase noise along the train [rad at the DCO]: the
        simulator's phase (``phase_err_out``, against the unmodulated
        carrier, one cycle on because the tuning word of cycle n acts during
        cycle n + 1) less the commanded modulation's phase, less the tuning
        word's integral.  Zero to 2e-5 rad with the noise off."""
        settle = self.cfg.lo.settle_cycles
        fref = self.cfg.lo.fref_hz
        n = f_cmd.size
        cmd = TWOPI * (np.cumsum(f_cmd)) / fref
        true = np.asarray(sim.phase_err_out)[settle + 1:settle + 1 + n] - cmd
        osc = true - TWOPI * np.cumsum(f_err) / fref
        return osc - osc[0]

    def _calibrate_offline(self, one_pri: np.ndarray, mode: str) -> tuple[float, list[dict]]:
        """``lo.dp_cal: offline``: ``dp_cal_iterations`` least-squares passes
        on the engine that will be used, starting from the gain as built;
        returns the corrected gain and the passes.  Each pass simulates three
        chirps and estimates on the last two: the first ramp starts from the
        locked loop (a half-size flyback) and would bias the estimate, which
        models a train of full flybacks (its highpass regressor wraps the
        segment's end to its start)."""
        cfg = self.cfg
        dp_gain = cfg.lo.dp_gain
        passes: list[dict] = []
        if cfg.lo.dp_cal != "offline":
            return dp_gain, passes
        fref = cfg.lo.fref_hz
        n_pri = one_pri.size
        train = np.tile(one_pri, 3)
        phase_cmd = TWOPI * np.cumsum(train) / fref
        for _ in range(cfg.lo.dp_cal_iterations):
            pm = self._modulator(dp_gain, "response")
            if mode == "response":
                out = pm.modulate(phase_cmd, fref, noise=False, seed=0).phase_out
            else:
                f_err, _ = self._simulate(train, dp_gain, False, 0)
                out = phase_cmd + TWOPI * np.cumsum(f_err) / fref
            est = offline_dp_gain(pm, phase_cmd[n_pri:], out[n_pri:], fref)
            est["dp_gain_before"] = dp_gain
            dp_gain = est["dp_gain_next"]
            passes.append(est)
        return dp_gain, passes

    def _event(self, f_cmd, nc, n_ramp, n_idle, noise, seed, ui99) -> ChirpResult:
        cfg = self.cfg
        dp_gain, passes = self._calibrate_offline(f_cmd[:n_ramp + n_idle], "event")
        cal = (ChirpFlybackLMS(dp_gain, cfg.lo.dp_cal_mu, cfg.lo.dp_cal_window_cycles, 0.3 * cfg.dco_sweep_hz)
               if cfg.lo.dp_cal == "online" else None)
        f_err, sim = self._simulate(f_cmd, dp_gain, noise, seed, cal)
        trace = None
        if cal is not None:
            settle = cfg.lo.settle_cycles
            trace = np.asarray(sim.cal_traces["dp_gain"])[settle:settle + f_cmd.size]
            dp_gain = float(trace[-1])
        return ChirpResult("event", cfg.lo.fref_hz, nc, n_ramp, n_idle, cfg.lo_mult, f_cmd, f_err, dp_gain,
                           dp_cal_trace=trace, dp_cal_passes=passes, ui_per_ref_cycle_p99=ui99,
                           vouches_for_spurs=True, note="cycle-accurate engine (loop, TDC, DCO quantisation)",
                           noise=bool(noise), osc_phase_dco_rad=self._osc_phase(sim, f_cmd, f_err) if noise else None,
                           notes=tuple(str(x) for x in getattr(sim, "notes", ())), tdc_dither_lsb=cfg.lo.tdc_dither_lsb)


_NOISY_CACHE: dict = {}


def noisy_chirp(cfg: RadarConfig, seed: int | None = None, n_chirps: int | None = None) -> ChirpResult:
    """The chirp train with the loop's noise sources on, seeded: the LO as
    the cycle-accurate loop makes it (its noise as the reference-rate record holds it, the TDC's
    jitter dithering its quantisation).  The last few runs are kept, keyed by
    everything the LO and the ramp depend on, so the statistical engine's
    spur search and the time engine's frame share one run."""
    seed = cfg.sim.seed if seed is None else seed
    n = cfg.time_chirps() if n_chirps is None else n_chirps
    key = (cfg.band, cfg.chirp.duration_s, cfg.chirp.idle_s, cfg.lo, int(seed), int(n))
    return _kept(key, lambda: ChirpEngine(cfg).run(noise=True, seed=seed, n_chirps=n))


def quiet_chirp(cfg: RadarConfig, n_chirps: int | None = None) -> ChirpResult:
    """The chirp train with the loop's noise sources off -- the curve that
    stands beside a noise file -- kept like ``noisy_chirp``'s runs: the
    statistical engine reads the frame's ramps of it for the share of the
    quantisation that repeats (0.2.47), on every run of a sweep."""
    n = cfg.time_chirps() if n_chirps is None else n_chirps
    key = ("quiet", cfg.band, cfg.chirp.duration_s, cfg.chirp.idle_s, cfg.lo, int(cfg.sim.seed), int(n))
    return _kept(key, lambda: ChirpEngine(cfg).run(noise=False, n_chirps=n))


def _kept(key, make) -> ChirpResult:
    hit = _NOISY_CACHE.get(key)
    if hit is None:
        hit = make()
        if len(_NOISY_CACHE) >= 4:
            _NOISY_CACHE.pop(next(iter(_NOISY_CACHE)))
        _NOISY_CACHE[key] = hit
    return hit


__all__ = ["ChirpEngine", "ChirpResult", "command_train", "noisy_chirp", "quadratic_reference", "quiet_chirp", "ui_per_ref_cycle_p99"]
