"""A point target that moves during the frame, as the range-Doppler map shows it.

The link budget's cell SNR is a target that stays in its range cell: every
chirp adds in phase at one range bin.  A target at ``v`` moves ``v x
frame`` meanwhile -- 19 cm at 30 m/s over 6.4 ms, five cells of 3.75 cm --
so its range response slides across the cells under the Doppler window and
no cell collects all of it.  The time engine has this by construction (its
delay is ``2 (R + v t) / c``); here the same beat phase is written down
chirp by chirp at the ADC's sample times, range- and Doppler-transformed
with the config's windows at the few frequencies that matter, and read:

- the peak, wherever it is (``walk_loss_db``: what the motion costs
  against the same target standing still; ``range_map_m`` /
  ``doppler_map_hz``: where it reads -- the range at the Doppler window's
  centre plus the Doppler's share of the beat frequency, about ``v f / S``:
  ``predicted``);
- the peak on the (padded) grid's cells (``grid_loss_db``: the walk and
  the scalloping together, what the time engine's strongest cell reads
  under the budget's SNR);
- the response at any other place of the map (``response_db``: the skirt
  this target lays on another target's cell -- a walking target's Doppler
  skirt in its own range cells is not a standing one's window).

Nothing here is a model of the walk: it is the sum the processing does,
evaluated on a noiseless tone (invariant #3: the statistical engine
computes, the time engine checks).
"""

from __future__ import annotations

import math

import numpy as np

from ..config.schema import C0, RadarConfig
from .windows import range_window, window

FINE = 16                               # evaluation points per (unpadded) bin, both ways


class MovingTarget:
    """One target's noiseless beat frame (range-windowed) and its transforms
    at chosen frequencies.  Amplitudes are relative to the coherent sum of
    a standing target at its exact frequencies (0 dB)."""

    def __init__(self, cfg: RadarConfig, range_m: float, velocity_mps: float, n_tx: int | None = None):
        self.cfg = cfg
        self.range_m, self.velocity_mps = float(range_m), float(velocity_mps)
        n = cfg.n_samples
        self.n_tx = cfg.mimo.n_tx if n_tx is None else n_tx
        self.m = cfg.chirp.n_chirps // self.n_tx                      # one transmitter's chirps (TDM), as the Doppler FFT takes them
        self.t = np.arange(n) / cfg.rx.adc_fs_hz
        self.k_pri = np.arange(self.m) * self.n_tx * cfg.chirp.pri_s  # chirp start times
        self.f0 = cfg.band.center_hz - 0.5 * cfg.band.sweep_hz
        self.slope = cfg.slope_hz_per_s
        self.w_r = range_window(cfg.processing.window_range, n, cfg.n_blank)
        self.w_d = window(cfg.processing.window_doppler, self.m)
        self.df = cfg.rx.adc_fs_hz / n                                # range bin [Hz]
        self.dfd = 1.0 / (self.m * self.n_tx * cfg.chirp.pri_s)       # Doppler bin [Hz]
        self._sig = self.tone() * self.w_r[None, :]
        self._norm = float(self.w_r.sum() * self.w_d.sum())
        self._peak: dict | None = None

    def tone(self) -> np.ndarray:
        """The noiseless beat frame ``(chirps, samples)`` of unit amplitude, not windowed: the time engine's beat phase
        (``engine/timedomain.py::beat_phase``) with the delay moving within the chirp too, the carrier phase the
        target's range gives it included."""
        tau = 2.0 * (self.range_m + self.velocity_mps * (self.k_pri[:, None] + self.t[None, :])) / C0
        phase = 2.0 * math.pi * (self.f0 * tau + self.slope * tau * self.t[None, :] - 0.5 * self.slope * tau * tau)
        return np.exp(1j * phase)

    # ------------------------------------------------------------ transforms
    def amplitude(self, beat_hz: np.ndarray, doppler_hz: np.ndarray) -> np.ndarray:
        """``|map|`` at every (Doppler, beat) pair of the two frequency lists, relative to the standing peak."""
        r = self._sig @ np.exp(-2j * math.pi * np.outer(self.t, np.atleast_1d(beat_hz)))            # (m, A)
        d = np.exp(-2j * math.pi * np.outer(np.atleast_1d(doppler_hz), self.k_pri)) @ (self.w_d[:, None] * r)
        return np.abs(d) / self._norm

    # ------------------------------------------------------------ where it is
    @property
    def walk_m(self) -> float:
        return abs(self.velocity_mps) * self.cfg.chirp.n_chirps * self.cfg.chirp.pri_s

    def predicted(self) -> tuple[float, float]:
        """``(beat, Doppler)`` [Hz] where the peak is expected.  With ``a =
        2 v / c`` the beat within chirp k is ``S tau_k + a (f0 + 2 S t)``:
        the delay at the chirp's start, the Doppler at the start frequency,
        and the delay growing during the chirp counted twice (once as
        range, once as the sweep having moved on).  The range window puts
        its weight at its centre ``t_c`` and the Doppler window at its own
        ``t_k`` (a DFT-even window's is half a step past the middle sample),
        so the peak reads ``R + v t_k + v (f0 + 2 S t_c) / S`` -- for a
        whole-chirp window ``v x f_end / S`` beyond the range at the
        Doppler window's centre; ``2 v f_c / c`` chirp to chirp."""
        t_c = float(np.sum(self.w_r * self.t) / np.sum(self.w_r))
        t_k = float(np.sum(self.w_d * self.k_pri) / np.sum(self.w_d))
        a = 2.0 * self.velocity_mps / C0
        beat = self.slope * 2.0 * (self.range_m + self.velocity_mps * t_k) / C0 + a * (self.f0 + 2.0 * self.slope * t_c)
        return beat, 2.0 * self.velocity_mps * self.cfg.band.center_hz / C0

    def peak(self) -> dict:
        """The peak anywhere near the predicted place and the peak on the grid's cells."""
        if self._peak is not None:
            return self._peak
        p = self.cfg.processing
        q_r, q_d = -(-FINE // p.range_pad), -(-FINE // p.doppler_pad)           # fine steps per padded cell
        step_r, step_d = self.df / (p.range_pad * q_r), self.dfd / (p.doppler_pad * q_d)
        beat0, dop0 = self.predicted()
        half_r = int(math.ceil((0.5 * self.walk_m / self.cfg.range_resolution_m + 1.5) * p.range_pad * q_r))
        half_d = 2 * p.doppler_pad * q_d
        ir = int(round(beat0 / step_r)) + np.arange(-half_r, half_r + 1)
        jd = int(round(dop0 / step_d)) + np.arange(-half_d, half_d + 1)
        a = self.amplitude(ir * step_r, jd * step_d)
        b, c = (int(x) for x in np.unravel_index(int(np.argmax(a)), a.shape))
        db = 20.0 * np.log10(np.maximum(a, 1e-300))
        top, off_c = _vertex(db[b, c - 1:c + 2]) if 0 < c < a.shape[1] - 1 else (float(db[b, c]), 0.0)
        top_d, off_b = _vertex(db[b - 1:b + 2, c]) if 0 < b < a.shape[0] - 1 else (float(db[b, c]), 0.0)
        top = top + (top_d - float(db[b, c]))                                   # the two parabolas' gains add near the top
        on_grid = a[np.ix_(jd % q_d == 0, ir % q_r == 0)]
        beat_pk, dop_pk = (ir[c] + off_c) * step_r, (jd[b] + off_b) * step_d
        self._peak = {"walk_loss_db": max(-top, 0.0), "grid_loss_db": float(-20.0 * math.log10(max(float(on_grid.max()), 1e-300))),
                      "beat_map_hz": float(beat_pk), "doppler_map_hz": float(dop_pk),
                      "range_map_m": float(beat_pk / self.slope * C0 / 2.0),
                      "at_edge": bool(c in (0, a.shape[1] - 1) or b in (0, a.shape[0] - 1))}
        return self._peak

    def response_db(self, beat_hz, doppler_hz, half_bins: float = 0.5) -> np.ndarray:
        """This target's response at each ``(beat, Doppler)`` place of the map
        [dB rel. its standing peak]: the highest within ``half_bins`` either
        way (a DFT-even window's spectrum is exactly zero at whole-bin
        offsets from a standing tone, where a single point would read
        nothing).  The Doppler frequency may be the unfolded one: the
        transform is periodic."""
        beat_hz, doppler_hz = np.atleast_1d(np.asarray(beat_hz, float)), np.atleast_1d(np.asarray(doppler_hz, float))
        box = np.arange(-int(round(half_bins * FINE)), int(round(half_bins * FINE)) + 1) / FINE
        r = self._sig @ np.exp(-2j * math.pi * np.outer(self.t, (beat_hz[:, None] + box[None, :] * self.df).ravel()))
        r = (self.w_d[:, None] * r).reshape(self.m, beat_hz.size, box.size)
        out = np.empty(beat_hz.size)
        for i in range(beat_hz.size):
            d = np.exp(-2j * math.pi * np.outer(doppler_hz[i] + box * self.dfd, self.k_pri)) @ r[:, i, :]
            out[i] = 20.0 * math.log10(max(float(np.abs(d).max()) / self._norm, 1e-300))
        return out


def _vertex(y) -> tuple[float, float]:
    """The top of the parabola through three equally spaced points and its offset from the middle one (in steps)."""
    y0, y1, y2 = (float(v) for v in y)
    den = y0 - 2.0 * y1 + y2
    if den >= 0.0:
        return y1, 0.0
    off = 0.5 * (y0 - y2) / den
    return y1 - 0.25 * (y0 - y2) * off, off


__all__ = ["MovingTarget", "FINE"]
