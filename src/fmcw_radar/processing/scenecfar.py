"""A CA-CFAR on a table of targets: what the other targets do to each one's threshold and detection.

``cfarstats.cfar_pd`` is one target on a map of noise.  On a table of
targets the cell under test and its training cells also hold the other
targets' responses -- steady, complex, each at the carrier phase its range
gives it -- so the training mean is higher and the cell itself is the sum
of the target and whatever the others lay on it.  Both are sums of the
noiseless maps (``moving.MovingTarget``: each target as it moves during the
frame, through the config's own windows and padding), so for one set of
carrier phases the detection probability is ``cfarstats.CfarForm.pd`` of
the summed complex field on those cells -- the CFAR's own test with that
field as the mean, the noise correlated from cell to cell as the windows
and the padding make it.  (Until 0.2.44 it was a function of two powers of
the field, the cell's and the training mean's: 0.02 low for a target
alone, see ``cfarstats``.)

**Carrier phases.**  A target's phase is ``4 pi R / lambda``: half a
wavelength of range (2.5 mm at 60 GHz) turns it once, far inside what a
table of targets knows of a person or a wall.  So every figure comes twice:

- *any phase* (the headline): each other target's phase taken as unknown and
  averaged over the points of a fixed, equidistributed sequence -- no random
  numbers, the same figures every run.  ``PHASE_DRAWS`` points to begin
  with; the average carries a sampling error (the spread of the sequence's
  ``PHASE_BLOCKS`` consecutive blocks), and while that is above
  ``PHASE_SE_TARGET`` in a probability the row quotes, the sequence is
  carried on, four times as long each time, up to ``PHASE_DRAWS_MAX``.  Two
  or three interferers are settled by the first batch; sixty comparable
  ones are not (0.414 for a ceiling that is 0.359: jcas60's fan 20 dB above
  its target, fmcw_radar#58) -- the row gives the error it is left with;
- *as given*: the phases the table's ranges give, to the digit -- what the
  time engine's frame of the same table holds.

Two targets a cell apart differ by several dB between the two readings; the
row says which is which.

**Two roads** (invariant #3).  The closed form above is the figure.
``SceneCfar.monte_carlo`` is the check: the same noiseless frames summed at
freshly drawn phases, white noise added at the ADC samples, the config's own
range-Doppler processing and the library's own ``ca_cfar_2d`` run on the
whole map, detections at the target's cell counted.  It shares the
noiseless frames with the closed form and nothing of the CFAR's statistics.

One look only (one TX, one RX); on a MIMO map the rows carry no such figures.
"""

from __future__ import annotations

import math

import numpy as np
from scipy.optimize import brentq

from ..config.schema import RadarConfig
from .cfar import ca_cfar_2d, cfar_window, threshold_factor
from .cfarstats import cfar_form, training_mask
from .moving import MovingTarget
from .rd import range_doppler_map
from .windows import range_window, window

PHASE_DRAWS = 256                       # carrier-phase sets the "any phase" figures begin with
PHASE_DRAWS_MAX = 4096                  # ... and stop at
PHASE_BLOCKS = 16                       # consecutive blocks of the sequence whose spread is the sampling error
PHASE_SE_TARGET = 0.005                 # the sequence is carried on while a quoted probability's error is above this
PD_CEILING_MARGIN = 0.05                # a ceiling this close above PD_REFERENCE: the "needs" figure is ill-conditioned
FIELD_OUTSIDE_MAX = 1e-4                # a field this far outside what the map's noise spans is not this map's
PD_REFERENCE = 0.9                      # the detection probability the "needs" figures are quoted at


def phase_sets(n_targets: int, own: int, draws: int = PHASE_DRAWS) -> np.ndarray:
    """``(draws, n_targets)`` carrier phases [rad]: target ``own`` at zero (only differences matter), every other
    one along its own equidistributed sequence ``2 pi frac((n + 1/2) sqrt(p_j))``, ``p_j`` the j-th prime -- the square
    roots of distinct primes are independent over the rationals, so the sets fill the torus evenly."""
    primes, k = [], 2
    while len(primes) < n_targets:
        if all(k % q for q in primes if q * q <= k):
            primes.append(k)
        k += 1
    n = np.arange(draws)[:, None] + 0.5
    ph = 2.0 * math.pi * np.mod(n * np.sqrt(np.array(primes, dtype=float))[None, :], 1.0)
    ph[:, own] = 0.0
    return ph


def block_se(values: np.ndarray) -> float:
    """Sampling error of the mean of ``values`` (one per phase set, in the sequence's order): the standard deviation
    of the means of ``PHASE_BLOCKS`` consecutive blocks over ``sqrt(PHASE_BLOCKS)``.  Honest for many phases (the
    sequence then behaves like independent draws); for two or three it overstates, the sequence being better than
    that."""
    v = np.asarray(values, dtype=float)
    if v.size < 2 * PHASE_BLOCKS:
        return 0.0
    b = v[:v.size - v.size % PHASE_BLOCKS].reshape(PHASE_BLOCKS, -1).mean(axis=1)
    return float(np.std(b, ddof=1) / math.sqrt(PHASE_BLOCKS))


class SceneCfar:
    """Every target's noiseless map on the config's grid, and the CA-CFAR's cells around each.

    ``targets``: ``(range_m, velocity_mps)`` each.  ``level_db``: each target's tone level, any common reference
    (a target standing on a cell would read it there).  ``noise_db``: the noise in one cell where each target
    reads, same reference -- thermal, the LO's, whatever is noise-like there.  ``stats``: ``cfar_statistics(cfg)``.
    """

    def __init__(self, cfg: RadarConfig, targets, level_db, noise_db, stats: dict):
        if cfg.mimo.n_virtual != 1:
            raise ValueError("SceneCfar is for one look (one TX, one RX)")
        self.cfg, self.stats = cfg, stats
        self.level_db = np.asarray(level_db, dtype=float)
        self.noise_db = np.asarray(noise_db, dtype=float)
        p = cfg.processing
        self._movers = [MovingTarget(cfg, r, v, 1) for r, v in targets]
        self.n_targets = len(self._movers)
        self._any_phase: dict[int, dict] = {}
        shape = (cfg.chirp.n_chirps * p.doppler_pad, cfg.n_samples * p.range_pad)
        (h0, _), (h1, _) = cfar_window(shape, p.cfar_guard, p.cfar_train)
        self.mask = training_mask(p.cfar_guard, p.cfar_train, shape)
        self.alpha = threshold_factor(int(self.mask.sum()), p.cfar_pfa)
        self.form = cfar_form(cfg)
        # pass 1: where each target's strongest cell is -- the cell its detection is read at
        self.cells = []
        for mv in self._movers:
            m = np.abs(range_doppler_map(mv.tone(), cfg))
            self.cells.append(tuple(int(x) for x in np.unravel_index(int(np.argmax(m)), m.shape)))
        # pass 2: every target's complex response on every target's window (centre and training cells), unit amplitude
        d_idx = [(c[0] + np.arange(-h0, h0 + 1)) % shape[0] for c in self.cells]
        r_idx = [(c[1] + np.arange(-h1, h1 + 1)) % shape[1] for c in self.cells]
        tr = np.nonzero(self.mask)
        self._unit = np.empty((self.n_targets, self.n_targets, 1 + tr[0].size), dtype=complex)   # [victim, source, cell]
        for j, mv in enumerate(self._movers):
            m = range_doppler_map(mv.tone(), cfg)
            for i in range(self.n_targets):
                patch = m[np.ix_(d_idx[i], r_idx[i])]
                self._unit[i, j, 0] = patch[h0, h1]
                self._unit[i, j, 1:] = patch[tr]
        # the fields have to be ones this map's noise could make: the detection probability is taken in the
        # directions the noise has on these cells, and what lies outside them would be dropped without a word
        for i in range(self.n_targets):
            out = self.form.outside(self._unit[i, i])
            if out > FIELD_OUTSIDE_MAX:
                raise ValueError(f"target {i}'s response on its CFAR cells lies {out:.1e} outside the map's own noise space "
                                 f"(limit {FIELD_OUTSIDE_MAX:g}): the map and the CFAR's statistics are not of one processing")

    # ------------------------------------------------------------ the field around one target
    def _field(self, i: int) -> tuple[np.ndarray, float]:
        """``(sources, cells)`` complex, the cell under test first, in units of target ``i``'s standing amplitude;
        and its standing power over the noise where it reads."""
        amp = 10.0 ** ((self.level_db - self.level_db[i]) / 20.0)
        return self._unit[i] * amp[:, None], float(10.0 ** ((self.level_db[i] - self.noise_db[i]) / 10.0))

    def _powers(self, i: int, phases: np.ndarray, only: int | None = None) -> np.ndarray:
        """The summed field at each phase set (rows of ``phases``), in units of target ``i``'s standing power: one
        row a set, columns the cell's power, the training cells' mean power, and the four numbers the detection
        probability needs (``CfarForm.coords``).  ``only``: that one source alone."""
        f, _ = self._field(i)
        if only is not None:
            f = f[only:only + 1]
            phases = phases[:, only:only + 1]
        tot = np.exp(1j * phases) @ f
        return np.concatenate([np.abs(tot[:, :1]) ** 2, np.mean(np.abs(tot[:, 1:]) ** 2, axis=1, keepdims=True),
                               self.form.coords(tot)], axis=1)

    def _over(self, q: np.ndarray) -> np.ndarray:
        """With no noise at all the cell beats its threshold or it does not."""
        return q[:, 0] > self.alpha * q[:, 1]

    def _pd_each(self, s: float, q: np.ndarray, shift_db: float = 0.0) -> np.ndarray:
        return self.form.pd(s * 10.0 ** (shift_db / 10.0) * q[:, 2:])

    def _pd(self, s: float, q: np.ndarray, shift_db: float = 0.0) -> float:
        return min(1.0, float(np.mean(self._pd_each(s, q, shift_db))))

    def _any(self, i: int) -> dict:
        """Target ``i`` among the others at any carrier phase: the phase sets it took, the field's numbers at each, what
        Pd 0.9 needs, and the sampling errors of the three probabilities the row quotes (the ceiling, the Pd as
        things are, the Pd where "needs" was found).  Kept, so ``row`` and ``pd`` read the same sets."""
        if i in self._any_phase:
            return self._any_phase[i]
        _, s = self._field(i)
        q_own = self._powers(i, np.zeros((1, self.n_targets)), only=i)
        snr = 10.0 * math.log10(s * float(q_own[0, 0]))
        need_alone = self._needs(snr, s, q_own)
        # a target alone has no phase to average over: one set, so "among the others" is the same arithmetic as
        # "alone" and equals it to the bit (a mean of 256 equal numbers is not that on every machine: 3.6e-15 dB
        # apart on the CI runners, fmcw_radar PR #62)
        draws = PHASE_DRAWS if self.n_targets > 1 else 1
        while True:
            q = self._powers(i, phase_sets(self.n_targets, i, draws))
            more = self.n_targets > 1 and draws < PHASE_DRAWS_MAX
            over = self._over(q)
            se = {"limit": block_se(over), "pd": block_se(self._pd_each(s, q)), "need": 0.0}
            # before the search for "needs" is paid for at this length: is the curve settled half way up -- at the
            # SNR that gives the target Pd 0.9 alone?
            if more and (max(se.values()) > PHASE_SE_TARGET or (need_alone is not None and float(np.mean(over)) >= PD_REFERENCE
                                                                and block_se(self._pd_each(s, q, need_alone)) > PHASE_SE_TARGET)):
                draws *= 4
                continue
            need = self._needs(snr, s, q)
            if need is not None:
                se["need"] = block_se(self._pd_each(s, q, need))
            if more and se["need"] > PHASE_SE_TARGET:
                draws *= 4
                continue
            break
        need_se_db = None
        if need is not None and self.n_targets > 1:
            # the error in dB: the probability's over the curve's slope there (a flat curve under its ceiling: many dB)
            slope = (self._pd(s, q, need + 0.05) - self._pd(s, q, need - 0.05)) / 0.1
            need_se_db = se["need"] / slope if slope > 1e-9 else None
        out = {"draws": draws, "q": q, "need": need, "need_alone": need_alone, "se": se,
               "need_se_db": need_se_db}
        self._any_phase[i] = out
        return out

    def _needs(self, snr_db: float, s: float, q: np.ndarray) -> float | None:
        """How many dB every echo on the map has to change by (the noise staying) for ``PD_REFERENCE``; ``None`` when
        no level gets there.  ``snr_db``: what the target's cell reads alone as things are -- the search is laid out
        in that SNR.

        Whether any level gets there is read off the field itself (with the noise gone the cell beats its threshold
        or it does not), and the search climbs from 20 dB in 10 dB steps instead of starting from a far end: the
        non-central chi-square of the SciPy the phone runs (1.8.1) takes a time that grows as the square root of the
        SNR -- 10 s for one call at 90 dB -- so a probe at 120 dB that only confirms "yes" cost 20 s a row there."""
        if float(np.mean(self._over(q))) < PD_REFERENCE:
            return None
        lo = -20.0 - snr_db
        if self._pd(s, q, lo) >= PD_REFERENCE:      # a threshold factor so low that noise alone gets there
            return lo
        for top in range(20, 121, 10):
            hi = top - snr_db
            if self._pd(s, q, hi) >= PD_REFERENCE:
                break
            lo = hi
        else:
            return None
        return float(brentq(lambda x: self._pd(s, q, x) - PD_REFERENCE, lo, hi, xtol=1e-9))

    def pd(self, i: int, snr_db: float | None = None, phases: str = "any") -> float:
        """Target ``i``'s detection probability at the SNR its cell would read alone (default the row's own; every
        echo scaled together, the noise staying).  ``phases``: ``"any"`` (the others' averaged over), ``"geometric"``
        (the table's), ``"alone"`` (the others left out)."""
        if phases not in ("any", "geometric", "alone"):
            raise ValueError(f"phases must be 'any', 'geometric' or 'alone', got {phases!r}")
        _, s = self._field(i)
        zero = np.zeros((1, self.n_targets))
        q_own = self._powers(i, zero, only=i)
        if snr_db is not None:
            s = 10.0 ** (snr_db / 10.0) / float(q_own[0, 0])
        if phases == "any":
            return self._pd(s, self._any(i)["q"])
        return self._pd(s, q_own if phases == "alone" else self._powers(i, zero))

    def row(self, i: int) -> dict:
        """Target ``i`` under the map's CA-CFAR: alone, among the others at any carrier phase, and at the phases the
        table gives.  SNRs are what its own cell reads with nothing else on the map (``snr_db``)."""
        f, s = self._field(i)
        zero = np.zeros((1, self.n_targets))
        q_own, q_geo = self._powers(i, zero, only=i), self._powers(i, zero)
        a = self._any(i)
        q_any = a["q"]
        t_own = q_own[:, 1]
        snr = 10.0 * math.log10(s * float(q_own[0, 0]))
        others_cell = float(np.sum(np.abs(np.delete(f[:, 0], i)) ** 2))
        others_train = float(np.sum(np.mean(np.abs(np.delete(f[:, 1:], i, axis=0)) ** 2, axis=1)))
        need = {"alone": a["need_alone"], "scene": a["need"], "geometric": self._needs(snr, s, q_geo)}

        def at(x):                                   # a level change -> the SNR its own cell would read alone
            return None if x is None else snr + x

        def loss(x):
            return None if x is None or need["alone"] is None else x - need["alone"]

        def dbc(x):
            return 10.0 * math.log10(x) if x > 0.0 else None

        return {"snr_db": snr,
                "pd_alone": self._pd(s, q_own), "pd_scene": self._pd(s, q_any),
                "pd_scene_geometric": self._pd(s, q_geo),
                # with no noise at all the cell beats its threshold or it does not: the ceiling no SNR lifts
                "pd_scene_limit": float(np.mean(self._over(q_any))),
                # what the phase average is good to (0 where nothing is averaged): the two probabilities', and the
                # "needs" figure's in dB -- large where the curve is flat under a ceiling barely above the reference
                "pd_scene_se": a["se"]["pd"], "pd_scene_limit_se": a["se"]["limit"], "snr_pd90_scene_se_db": a["need_se_db"],
                # Pd 0.9 is reached, but under a ceiling barely above it: the "needs" figure is set by how the curve
                # creeps up to that ceiling, and moves by many dB with where the targets sit in their cells
                "pd90_near_ceiling": bool(need["scene"] is not None
                                          and float(np.mean(self._over(q_any))) < PD_REFERENCE + PD_CEILING_MARGIN),
                "pd_scene_geometric_limit": float(self._over(q_geo)[0]),
                "snr_pd90_alone_db": at(need["alone"]), "snr_pd90_scene_db": at(need["scene"]),
                "snr_pd90_scene_geometric_db": at(need["geometric"]),
                "scene_loss_db": loss(need["scene"]), "scene_loss_geometric_db": loss(need["geometric"]),
                "cell_others_dbc": dbc(others_cell), "training_own_dbc": dbc(float(t_own[0])),
                "training_others_dbc": dbc(others_train),
                # the training mean's expectation with the others over without, any phase (cross terms average out)
                "threshold_rise_db": 10.0 * math.log10((1.0 + s * (float(t_own[0]) + others_train)) / (1.0 + s * float(t_own[0]))),
                "phase_draws": a["draws"]}

    # ------------------------------------------------------------ the check
    def monte_carlo(self, i: int, trials: int, seed: int = 0, snr_db: float | None = None, phases: str = "random",
                    alone: bool = False) -> dict:
        """Frames of the whole table plus white noise through the config's own processing and ``ca_cfar_2d`` on the
        whole map; how often target ``i``'s cell is over its threshold.

        ``snr_db``: the SNR its cell would read alone (every echo scaled together, the noise staying; default the
        row's own).  ``phases``: ``"random"`` draws every target's carrier phase afresh each frame, ``"geometric"``
        keeps the table's.  ``alone``: the other targets left out."""
        if phases not in ("random", "geometric"):
            raise ValueError(f"phases must be 'random' or 'geometric', got {phases!r}")
        cfg, p = self.cfg, self.cfg.processing
        f, s = self._field(i)
        own = float(np.abs(f[i, 0]) ** 2)
        if snr_db is not None:
            s = 10.0 ** (snr_db / 10.0) / own
        amp = 10.0 ** ((self.level_db - self.level_db[i]) / 20.0)
        idx = [i] if alone else list(range(self.n_targets))
        tones = np.stack([amp[j] * self._movers[j].tone() for j in idx])
        m, n = tones.shape[1:]
        w_r = range_window(p.window_range, n, cfg.n_blank)
        w_d = window(p.window_doppler, m)
        # one cell's noise is sigma^2 sum(w^2) / sum(w)^2 on each axis (unit-sum windows); it is to be 1 / s
        sigma = math.sqrt(w_r.sum() ** 2 * w_d.sum() ** 2 / (np.sum(w_r ** 2) * np.sum(w_d ** 2)) / s)
        rng = np.random.default_rng(seed)
        hits = 0
        for _ in range(int(trials)):
            ph = rng.uniform(0.0, 2.0 * math.pi, len(idx)) if phases == "random" else np.zeros(len(idx))
            frame = np.tensordot(np.exp(1j * ph), tones, axes=1)
            frame = frame + sigma * (rng.standard_normal((m, n)) + 1j * rng.standard_normal((m, n))) / math.sqrt(2.0)
            power = np.abs(range_doppler_map(frame, cfg)) ** 2
            _, det = ca_cfar_2d(power, p.cfar_guard, p.cfar_train, p.cfar_pfa)
            hits += bool(det[self.cells[i]])
        return {"detections": hits, "trials": int(trials), "pd": hits / int(trials),
                "snr_db": 10.0 * math.log10(s * own), "phases": phases}


__all__ = ["PHASE_DRAWS", "PD_REFERENCE", "phase_sets", "SceneCfar"]
