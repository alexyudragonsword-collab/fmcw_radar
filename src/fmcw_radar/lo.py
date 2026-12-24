"""The one LO: the vendored ADPLL at ``center / mult`` behind an ideal multiplier.

Two things come out of here and nothing else makes them:

* :func:`build_adpll` -- the vendored pll_simulator ADPLL (TDC mode, PI loop
  synthesised for the config's bandwidth and phase margin) that the chirp
  engine (``fmcw_radar.chirp``) modulates and the response engine
  linearises.  One object, built from the config alone.
* :class:`LOProfile` -- the LO's phase-noise PSD at the *carrier*
  (``band.center_hz``), ``S_phi(f)`` in rad^2/Hz double-sideband: the
  ADPLL's own small-signal budget (``analyze()``, the pll_simulator linear
  model) times ``mult^2``, or a pll_simulator clock-profile YAML scaled the
  same way.  The transmit and receive mixers share it; the beat signal sees
  it only through range correlation (``fmcw_radar.phase_noise``, invariant
  #2).  There is no receive-side LO object anywhere (tests/test_invariants.py).

The multiplier is ideal: phase x N, phase noise +20 log N, no floor of its
own (source: assumed, like every front-end placeholder).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .config.schema import RadarConfig
from .vendor.polartx.vendor.pllsim.arch.adpll import ADPLL, ADPLLConfig, DLFConfig
from .vendor.polartx.vendor.pllsim.blocks.oscillator import OscConfig
from .vendor.polartx.vendor.pllsim.blocks.tdc import TDCConfig
from .vendor.polartx.vendor.pllsim.core.boundaries import tdc_dead_zone
from .vendor.polartx.vendor.pllsim.core.freqresp import default_grid
from .vendor.polartx.vendor.pllsim.core.tdcspurs import code_span
from .vendor.polartx.vendor.pllsim.synth import design_adpll_dlf

TWOPI = 2.0 * np.pi
PACKAGE_DIR = Path(__file__).resolve().parent


def resolve_data_file(path: str, repo_root: Path | None = None) -> Path:
    """A data path as a config writes it, made absolute: absolute as it is;
    else the bundled copy inside the package, the checkout root, then the
    working directory (d2d_link's rule)."""
    p = Path(path)
    if p.is_absolute():
        return p
    root = repo_root or PACKAGE_DIR.parents[1]
    for cand in (PACKAGE_DIR / p, root / p, Path.cwd() / p):
        if cand.exists():
            return cand
    return p


def build_adpll(cfg: RadarConfig) -> ADPLL:
    """The vendored ADPLL of the config: DCO at ``center / mult`` with the
    config's (or the placeholder's) noise figures, a TDC of the given
    resolution, a PI loop synthesised against the exact z-domain model for
    ``loop_bw_hz`` / ``phase_margin_deg`` (polar_tx's ``ble_adpll`` recipe)."""
    lo = cfg.lo
    fout = cfg.dco_center_hz
    alpha, rho = design_adpll_dlf(lo.fref_hz, lo.loop_bw_hz, lo.phase_margin_deg)
    pn, _ = cfg.lo_value("dco_pn_dbchz")
    floor, _ = cfg.lo_value("dco_pn_floor_dbchz")
    tres, _ = cfg.lo_value("tdc_res_s")
    tjit, _ = cfg.lo_value("tdc_jitter_s")
    osc = OscConfig(f0=fout, gain=lo.kdco_hz, pn_dbchz=pn, pn_foffset=lo.dco_pn_offset_hz,
                    pn_f1f3=lo.dco_pn_f1f3_hz, pn_floor_dbchz=floor)
    tdc = TDCConfig(t_res=tres, jitter_rms_s=tjit, dither_lsb=lo.tdc_dither_lsb, dither_gain_error=lo.tdc_dither_gain_error)
    span = code_span(tdc, fout)                  # one DCO period over the TDC's range
    if span > 1.0:
        # polar_tx's finding behind its B1 (polar_tx#19): the counter reads whole DCO cycles and the TDC the
        # fraction, so a TDC shorter than a period saturates every cycle.  A broken loop, not a noisy one, and
        # the linear analysis would describe a TDC that works: refused for every engine.
        raise ValueError(f"lo.tdc_res_s = {tres * 1e12:g} ps: the {tdc.n_bits}-bit TDC covers {1.0 / span:.2f} of the "
                         f"{1e12 / fout:.1f} ps DCO period and would saturate every cycle; it must span one period")
    return ADPLL(ADPLLConfig(fref=lo.fref_hz, fout=fout, osc=osc, dlf=DLFConfig(alpha=alpha, rho=rho),
                             mode="tdc", tdc=tdc, ref_pn_dbchz=lo.ref_pn_dbchz,
                             int_band=(1e3, lo.fref_hz / 2.0)))


#: the profile's terms a cycle-accurate chirp curve already is with the loop's noise off: the TDC's and the DCO's
#: quantisation, and with the subtractive TDC dither on what its subtraction leaves (the DTC's gain error, and the
#: TDC read against the nominal DCO period while the ramp holds the DCO off it)
CURVE_TERMS = ("tdc_quant", "dco_quant", "tdc_dither_gain", "tdc_dither_mod")

#: the profile's terms a ramp can make a pattern of: the two quantisers'.  A linear budget calls them white noise; on
#: a ramp, as far as nothing dithers them, their error is the same on every chirp (``LOProfile.varying``)
PATTERN_TERMS = ("tdc_quant", "dco_quant")


def dither_freq_dev_rms_hz(cfg: RadarConfig) -> float:
    """The RMS deviation of the DCO from its centre over a ramp, weighted as
    the range FFT weights the noise (the window squared): what
    ``ADPLL.tdc_dither_mod_residual`` wants for a windowed ramp.  A centred
    Hann holds most of its weight where the sawtooth crosses zero: 141 MHz
    for a 1 GHz sweep at the DCO, against 289 MHz unweighted."""
    from .processing.windows import range_window

    n = cfg.n_samples
    w2 = range_window(cfg.processing.window_range, n, cfg.n_blank) ** 2
    dev = cfg.dco_sweep_hz * ((np.arange(n) + 0.5) / n - 0.5)
    return float(np.sqrt(np.sum(w2 * dev * dev) / np.sum(w2)))


def _dither_mod_psd(cfg: RadarConfig, pll: ADPLL, f: np.ndarray) -> np.ndarray | None:
    """The subtractive dither's residual under the chirp [rad^2/Hz at the DCO]
    on ``f`` (the continuous-time output, at any offset), or None with the dither off: the TDC
    reads against the nominal DCO period while the ramp holds the DCO off
    it, an error the dither turns from a pattern every ramp repeats into
    noise (pll_simulator#80; 19.5 dB under the quantisation for a 12.2 ps
    TDC and +-500 MHz on 15 GHz, before the window's weighting)."""
    if cfg.lo.tdc_dither_lsb <= 0.0 or cfg.dco_sweep_hz <= 0.0:
        return None
    return np.asarray(pll.tdc_dither_mod_residual(f, dither_freq_dev_rms_hz(cfg)), dtype=float)


def parked_lo(cfg: RadarConfig) -> dict:
    """The LO while it is *not* ramping, which the linear profile does not
    vouch for (ROADMAP P1 #1(c)).

    An integer-N TDC loop with less than half a TDC bin of RMS dither at
    the TDC's input parks inside one bin: the loop cannot see the DCO drift
    there, and the cycle-accurate engine reads more in-band phase noise
    than ``analyze()`` -- pllsim's ``tdc_dead_zone`` (pll_simulator #77),
    measured on the default loop through the vendored copy, mean over 30 /
    100 / 300 kHz: on the 12.2 ps TDC (0.2.12) +18.8 dB with no TDC jitter,
    +14.9 dB at the 1 ps placeholder (0.09 bin), +4.2 at 3 ps, +0.9 at 5 ps
    (0.41 bin: flagged, nearly harmless), +1.1 at 6.5 ps (0.53 bin: not
    flagged); on the 5 ps placeholder before it, +15.8 dB at 30 kHz with no
    jitter, +5.5 dB at 1 ps (0.22 bin), +0.1 dB at 2 ps (0.41 bin).
    A frequency ramp sweeps the fraction of a cycle the TDC reads across
    its bins every reference cycle: the level on the ramp is the profile's
    (within 0.6 dB on the 5 ps TDC), but on the 12.2 ps TDC the sweep is no
    dither -- the error repeats ramp after ramp (0.2.15, pll_simulator#80;
    tests/test_lo_noise_split.py).  The parked LO is a separate matter: the
    carrier (CW), and the ``chirp.idle_s`` it spends at the ramp's start
    frequency between ramps.  Each is in the dead zone only if *that*
    frequency is an integer multiple of the reference.

    The subtractive TDC dither (``lo.tdc_dither_lsb``) counts in
    ``dither_bins`` with its own RMS, 0.29 bin an LSB: 1 LSB (0.30 bin) is
    still flagged and still reads +2.8 dB parked, 3 LSB (0.87) is not and
    reads +0.65 dB (tests/test_tdc_dither.py).

    Returns ``known`` (False for a profile read from a file: its loop is
    not ours to analyse), ``dither_bins``, ``fcw_center`` / ``fcw_idle``,
    ``dead_zone_center`` / ``dead_zone_idle``, ``idle_s`` and the share of
    the PRI spent idle."""
    out = {"known": cfg.lo.profile is None, "idle_s": cfg.chirp.idle_s, "idle_fraction": cfg.chirp.idle_s / cfg.chirp.pri_s,
           "dither_bins": None, "fcw_center": None, "fcw_idle": None, "dead_zone_center": None, "dead_zone_idle": None}
    if not out["known"]:
        return out
    pll = build_adpll(cfg)
    t_res = float(pll.cfg.tdc.t_res)
    dither = float(pll.tdc_dither_rms_s())
    fcw_c = cfg.dco_center_hz / cfg.lo.fref_hz
    fcw_i = (cfg.dco_center_hz - 0.5 * cfg.dco_sweep_hz) / cfg.lo.fref_hz
    out.update(dither_bins=dither / t_res, fcw_center=fcw_c, fcw_idle=fcw_i,
               dead_zone_center=bool(tdc_dead_zone(fcw_c, t_res, dither)), dead_zone_idle=bool(tdc_dead_zone(fcw_i, t_res, dither)))
    return out


@dataclass
class LOProfile:
    """S_phi(f) of the LO at the carrier, interpolated in (log f, dB) between
    the grid points, the first value held below the grid and the last held
    flat above it (the DCO floor runs to the waveform's Nyquist: d2d_link's
    ``profile_above: floor`` reading).  ``spurs`` are ``(offset_hz, peak
    phase [rad])`` at the carrier -- none for the ADPLL's own analysis of an
    integer-N loop, the file's table otherwise.

    ``components`` is the same PSD by source on the same grid (the ADPLL's
    own breakdown: ``ref``, ``dco``, ``tdc_quant``, ``dco_quant``,
    ``tdc_jitter``; with the subtractive TDC dither on also
    ``tdc_dither_mod`` and, for a DTC gain error, ``tdc_dither_gain``).  A profile read from a file has the file's own breakdown
    if it carries one; a file without one read under the event chirp engine
    is ``file`` plus the chirp generator's two quantisation terms, which the
    file does not know of and the chirp curve carries; otherwise None.  It is what lets the time engine split the
    LO's noise with the chirp engine without counting anything twice: the
    cycle-accurate error curve already *is* the TDC's and the DCO's
    quantisation (``without("tdc_quant", "dco_quant")`` is what is left to
    synthesise), and with the loop's noise sources on it is the loop's
    record at the reference instants, which the time engine joins by
    straight lines: ``in_record`` is the part of the profile that is, and
    ``beyond_record()`` what is left -- what the DCO does between two
    instants.  The profile itself is the output's continuous-time phase at
    every offset (pll_simulator#94), not that record."""

    f_hz: np.ndarray
    s_phi: np.ndarray                   # rad^2/Hz, double-sideband, at the carrier
    carrier_hz: float
    mult: int
    source: str
    spurs: tuple[tuple[float, float], ...] = ()
    components: dict | None = None      # name -> rad^2/Hz on f_hz, summing to s_phi
    notes: tuple[str, ...] = ()         # the loop's own analysis notes, verbatim (none for a profile read from a file)
    in_record: np.ndarray | None = None  # rad^2/Hz on f_hz: the part of s_phi the loop's reference-rate record is, joined by straight lines
    pattern: np.ndarray | None = None    # rad^2/Hz on f_hz: what ``varying`` took out as the same on every chirp (not in s_phi)

    def without(self, *names: str) -> "LOProfile":
        """The profile less the named sources (those it does not have are
        ignored; a profile with no breakdown is returned as it is)."""
        if not self.components:
            return self
        drop = [k for k in names if k in self.components]
        if not drop:
            return self
        s = np.maximum(self.s_phi - sum(self.components[k] for k in drop), 1e-300)
        rest = {k: v for k, v in self.components.items() if k not in drop}
        return LOProfile(self.f_hz, s, self.carrier_hz, self.mult, f"{self.source}; less {', '.join(drop)}", self.spurs, rest, self.notes)

    def beyond_record(self) -> "LOProfile":
        """The profile less what the loop's reference-rate record already is
        once its samples are joined by straight lines: what the DCO does
        between two reference instants, which no record taken at them holds
        (a white floor well inside the loop's bandwidth, 3.3 times the DCO's
        walk at fref, 42 dB under the default profile at 1 MHz; the DCO alone
        far out).  It is what is left to synthesise beside a
        cycle-accurate chirp curve run with its noise on."""
        if self.in_record is None:
            raise ValueError("the profile does not say what the reference-rate record holds of it")
        s = np.maximum(self.s_phi - self.in_record, 1e-300)
        return LOProfile(self.f_hz, s, self.carrier_hz, self.mult, f"{self.source}; less the reference-rate record",
                         self.spurs, None, self.notes)

    def varying(self, repeating: float) -> "LOProfile":
        """The profile less the share ``repeating`` of its quantisation
        terms (``PATTERN_TERMS``): what of the LO's noise differs from one
        chirp to the next.

        On a ramp the TDC's input walks the same path on every chirp, so its
        quantisation error -- white noise in a linear budget -- repeats as
        far as the loop's noise does not dither it.  What repeats is not
        noise on a range-Doppler map: it stays in the target's own Doppler
        row (the ghost targets), and only the rest spreads over the rows.
        The share comes from the cycle-accurate run
        (``engine.statistical.pattern_share``), not from this profile.

        What was taken out is kept as ``pattern``: it is still phase on the
        tone, and the noise beats with it (``RangeCorrelation.beat_sideband``)."""
        if not 0.0 <= repeating <= 1.0:
            raise ValueError(f"the repeating share is a fraction of the quantisation terms, not {repeating!r}")
        names = [k for k in PATTERN_TERMS if self.components and k in self.components]
        if repeating == 0.0 or not names:
            return self
        gone = repeating * sum(self.components[k] for k in names)
        comp = {k: (v * (1.0 - repeating) if k in names else v) for k, v in self.components.items()}
        rec = None if self.in_record is None else np.maximum(self.in_record - gone, 0.0)
        return LOProfile(self.f_hz, np.maximum(self.s_phi - gone, 1e-300), self.carrier_hz, self.mult,
                         f"{self.source}; less the {repeating:.2f} of {', '.join(names)} that repeats chirp to chirp",
                         self.spurs, comp, self.notes, rec, gone if self.pattern is None else self.pattern + gone)

    def above(self, f_split_hz: float) -> "LOProfile":
        """The profile above ``f_split_hz`` only (nothing below it)."""
        keep = self.f_hz > f_split_hz
        if not np.any(keep):
            raise ValueError(f"the profile has nothing above {f_split_hz:g} Hz")
        f = np.concatenate([[f_split_hz * (1.0 - 1e-9), f_split_hz], self.f_hz[keep]])
        edge = float(self.psd(np.array([f_split_hz * (1.0 + 1e-9)]))[0])
        s = np.concatenate([[1e-300, edge], self.s_phi[keep]])
        comp = None
        if self.components:
            comp = {k: np.concatenate([[0.0, float(np.interp(f_split_hz, self.f_hz, v))], v[keep]]) for k, v in self.components.items()}
        return LOProfile(f, s, self.carrier_hz, self.mult, f"{self.source}; above {f_split_hz / 1e6:g} MHz only",
                         tuple(sp for sp in self.spurs if sp[0] > f_split_hz), comp)

    @classmethod
    def from_config(cls, cfg: RadarConfig) -> "LOProfile":
        n = cfg.lo_mult
        if cfg.lo.profile is None:
            pll = build_adpll(cfg)
            # the loop is a sampled system with two spectra (pll_simulator#94): ``pn_breakdown`` is the
            # output's continuous-time phase, at every offset -- what a mixer sees, and what this profile
            # is; ``pn_sampled`` is the phase at the reference instants, periodic in fref.  Until 0.2.45
            # this profile was the first up to fref / 2 and the DCO alone above it, a splice the model
            # no longer needs: above fref / 2 it is the DCO with what the held correction takes back
            # and puts in (2.4 dB over the DCO alone at 0.6 fref, 0.35 dB at 1.5 fref), out to the
            # waveform's Nyquist.  The grid is the one the splice had.
            f0 = np.asarray(default_grid(1e2, 1e9), dtype=float)
            f = np.concatenate([f0[f0 <= 0.5 * cfg.lo.fref_hz],
                                np.geomspace(0.5 * cfg.lo.fref_hz * 1.0001, 100.0 * cfg.band.sweep_hz, 120)])
            ana = pll.analyze(f)
            s = np.asarray(ana.pn_breakdown["total"], dtype=float) * n * n
            comp = {k: np.asarray(v, dtype=float) * n * n for k, v in ana.pn_breakdown.items() if k != "total"}
            # what the reference-rate record holds of it once its samples are joined by straight lines
            # (the time engine's reading of the chirp curve): the record's own spectrum times sinc^4,
            # which is every term that reaches the output through the tuning word, whole, and the DCO's
            # less what it does between two instants
            join = np.sinc(f / cfg.lo.fref_hz) ** 4
            rec = np.where(join > 0.0, np.asarray(ana.pn_sampled["total"], dtype=float), 0.0) * join * n * n
            mod = _dither_mod_psd(cfg, pll, f)
            if mod is not None:
                # analyze() does not see the chirp: the dither's residual under it is the loop's own method
                # (it reaches the output through the word: the joined record holds all of it)
                comp["tdc_dither_mod"] = mod * n * n
                s = s + comp["tdc_dither_mod"]
                rec = rec + comp["tdc_dither_mod"]
            return cls(f, s, cfg.band.center_hz, n,
                       f"vendored ADPLL analyze() at {cfg.dco_center_hz / 1e9:.4g} GHz x{n}, the continuous-time output "
                       f"(source: assumed)", components=comp, notes=tuple(str(x) for x in ana.notes),
                       in_record=np.minimum(rec, s))
        import yaml

        p = resolve_data_file(cfg.lo.profile)
        with open(p, encoding="utf-8") as fh:
            d = yaml.safe_load(fh) or {}
        for key in ("f0_hz", "f_hz", "l_dbc_hz"):
            if key not in d:
                raise ValueError(f"{p}: clock profile is missing {key!r}")
        f = np.asarray(d["f_hz"], dtype=float)
        l_dbc = np.asarray(d["l_dbc_hz"], dtype=float) + cfg.lo.profile_shift_db
        if f.ndim != 1 or f.size < 2 or np.any(np.diff(f) <= 0.0) or np.any(f <= 0.0):
            raise ValueError(f"{p}: f_hz must be positive and strictly ascending")
        # the file describes its own carrier f0; the DCO runs at center / mult,
        # an ideal divider / multiplier scales phase by the frequency ratio
        scale = (cfg.dco_center_hz / float(d["f0_hz"])) ** 2 * n * n
        s = 2.0 * 10.0 ** (l_dbc / 10.0) * scale
        amp = np.sqrt(scale)
        spurs = tuple((float(r["f_hz"]), 2.0 * 10.0 ** ((float(r["dbc"]) + cfg.lo.profile_shift_db) / 20.0) * amp)
                      for r in (d.get("spurs") or []))
        source = f"{p.name}: {d.get('source', '')} x{n}"
        comp, notes = None, ()
        if d.get("components"):
            # a file that says what its total is made of (tools/export_lo_profile.py writes it): the same
            # split as the live analysis, nothing to add
            comp = {str(k): 2.0 * 10.0 ** ((np.asarray(v, dtype=float) + cfg.lo.profile_shift_db) / 10.0) * scale
                    for k, v in d["components"].items()}
            if any(v.shape != f.shape for v in comp.values()):
                raise ValueError(f"{p}: every component must be on the f_hz grid")
            if not np.allclose(sum(comp.values()), s, rtol=1e-6):
                raise ValueError(f"{p}: the components do not sum to l_dbc_hz")
        elif cfg.lo.engine == "event":
            # another synthesiser's noise under this library's chirp generator.  The cycle-accurate chirp
            # curve carries the generator's TDC and DCO quantisation whatever noise file is named, and the
            # file knows nothing of it: it is added here once, as the same two terms the live analysis has,
            # so both engines count it and neither counts it twice (the time engine takes it back out of
            # what it synthesises, because the curve already is it)
            # (the continuous-time terms, at every offset of the file: the curve joined by straight lines
            # is them above fref / 2 too -- until 0.2.45 they stopped there)
            pll = build_adpll(cfg)
            bd = pll.analyze(f).pn_breakdown
            comp = {"file": s}
            for name in ("tdc_quant", "dco_quant", "tdc_dither_gain"):
                if name in bd:
                    comp[name] = np.asarray(bd[name], dtype=float) * n * n
            mod = _dither_mod_psd(cfg, pll, f)
            if mod is not None:
                comp["tdc_dither_mod"] = mod * n * n
            s = sum(comp.values())
            source += "; plus the chirp generator's TDC and DCO quantisation (the vendored ADPLL's analyze())"
            notes = ("The noise is a file's, the chirp is this library's two-point ADPLL's: the generator's TDC and DCO "
                     "quantisation is added to the file's profile (the cycle-accurate chirp curve carries it, the file does not).",)
        rec = None
        if d.get("in_record_dbc_hz") is not None:
            rec = 2.0 * 10.0 ** ((np.asarray(d["in_record_dbc_hz"], dtype=float) + cfg.lo.profile_shift_db) / 10.0) * scale
            if rec.shape != f.shape:
                raise ValueError(f"{p}: in_record_dbc_hz must be on the f_hz grid")
            if np.any(rec > s * (1.0 + 1e-6)):
                raise ValueError(f"{p}: in_record_dbc_hz is above l_dbc_hz")
        return cls(f, s, cfg.band.center_hz, n, source, spurs, comp, notes, rec)

    def psd(self, f) -> np.ndarray:
        """S_phi(f) [rad^2/Hz, DSB] at the carrier on any grid."""
        f = np.asarray(f, dtype=float)
        lf = np.log10(np.maximum(f, self.f_hz[0]))
        ls = np.interp(lf, np.log10(self.f_hz), np.log10(np.maximum(self.s_phi, 1e-300)))
        return 10.0 ** ls

    def l_dbc(self, f) -> np.ndarray:
        """Single-sideband L(f) [dBc/Hz] at the carrier."""
        return 10.0 * np.log10(np.maximum(self.psd(f), 1e-300) / 2.0)

    def rms_phase_rad(self, f1: float, f2: float, n: int = 2000) -> float:
        """Integrated phase [rad RMS] over [f1, f2] (trapezoid in log f)."""
        f = np.geomspace(f1, f2, n)
        trap = getattr(np, "trapezoid", None) or np.trapz
        return float(np.sqrt(trap(self.psd(f), f)))


__all__ = ["build_adpll", "LOProfile", "parked_lo", "resolve_data_file"]
