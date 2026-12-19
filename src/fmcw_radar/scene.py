"""A target table kept outside the radar's config.

A scene -- a person as several scatterers, the ghosts behind a wall, a
fan's blades -- belongs to whoever studies it, not to the radar: the same
table is read by this library's report and by the other side of a
comparison (jcas60's 802.11ay sensing).  ``load_scene`` reads such a table
and ``Scene.apply`` puts it in the place of the config's own targets; the
result is an ordinary frozen ``RadarConfig``, so the engines still read
nothing else (invariant #1), and the report says where its targets came
from (file name and SHA-256 of the file's bytes).

The file is a YAML mapping with the config's own two keys and nothing
else::

    target:                      # the primary: the budget and detection lines are about it
      {kind: human, range_m: 4.0, velocity_mps: 1.2}
    extra_targets:               # optional
      - {kind: custom, range_m: 4.15, velocity_mps: 2.8, rcs_dbsm: -12.0}
      - {kind: custom, range_m: 7.3, velocity_mps: -1.2, rcs_dbsm: -20.0}

Each entry takes the fields of ``TargetConfig`` (kind, range_m,
velocity_mps, angle_deg, rcs_dbsm); a field left out takes that class's
default, never the config's target it replaces.  A kind without
``rcs_dbsm`` reads the sourced typical value, as in a config (invariant
#5); anything the sources table has no kind for is ``custom`` with its
RCS written down.
"""

from __future__ import annotations

import dataclasses
import hashlib
from dataclasses import dataclass
from pathlib import Path

from .config.loader import _build
from .config.schema import RadarConfig, TargetConfig

KEYS = ("target", "extra_targets")


@dataclass(frozen=True)
class Scene:
    target: TargetConfig
    extra_targets: tuple[TargetConfig, ...]
    file: str                           # the file's name, no directory: the report must not depend on where it was run
    sha256: str                         # of the file's bytes

    @property
    def n_targets(self) -> int:
        return 1 + len(self.extra_targets)

    def apply(self, cfg: RadarConfig) -> RadarConfig:
        """``cfg`` with this scene in the place of its own targets (all of them)."""
        return dataclasses.replace(cfg, target=self.target, extra_targets=self.extra_targets)

    def provenance(self) -> dict:
        return {"source": "file", "file": self.file, "sha256": self.sha256, "n_targets": self.n_targets}


def load_scene(path: str | Path) -> Scene:
    import yaml

    path = Path(path)
    raw = path.read_bytes()
    data = yaml.safe_load(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise TypeError(f"{path.name}: a scene is a mapping with the keys 'target' (the primary: the budget and detection lines "
                        f"are about it) and optionally 'extra_targets' (a list), as in a config; got {type(data).__name__}")
    unknown = sorted(set(data) - set(KEYS))
    if unknown:
        raise KeyError(f"{path.name}: unknown scene key {unknown[0]!r} (valid: {list(KEYS)}); a scene replaces the targets "
                       f"and nothing else of the config")
    if "target" not in data:
        raise KeyError(f"{path.name}: a scene needs 'target', the primary one (the budget and detection lines are about it)")
    extra = data.get("extra_targets") or []
    if not isinstance(extra, (list, tuple)):
        raise TypeError(f"{path.name}: 'extra_targets' is a list of targets, got {type(extra).__name__}")
    return Scene(target=_build(TargetConfig, data["target"], f"{path.name}: target"),
                 extra_targets=tuple(_build(TargetConfig, t, f"{path.name}: extra_targets[{i}]") for i, t in enumerate(extra)),
                 file=path.name, sha256=hashlib.sha256(raw).hexdigest())


def config_scene(cfg: RadarConfig) -> dict:
    """The provenance of targets that are the config's own."""
    return {"source": "config", "n_targets": len(cfg.targets)}


__all__ = ["Scene", "load_scene", "config_scene", "KEYS"]
