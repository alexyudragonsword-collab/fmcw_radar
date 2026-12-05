import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "tests"))

CONFIG = REPO / "configs" / "radar_60g_sensing.yaml"

#: Until 0.2.37 the 60 GHz band's antenna gains were placeholders: 10 dBi a channel -- a sub-array, four to five elements
#: -- and the transmitter 8 dB backed off to the EIRP limit (12 + 10 - 14).  What the band reads now is one element's
#: 3.5 dBi and 1.5 dB of backoff (configs/radar_60g_sensing_subarray.yaml is the old radar).  The mechanism tests that
#: were written at the old levels -- an EIRP of 22 dBm at full power, a human at 5 m 43 dB over the noise -- keep them
#: through these overrides, so their thresholds keep their meaning; the tests of the default config read the new numbers.
SUBARRAY = {"frontend.tx_gain_dbi": 10.0, "frontend.rx_gain_dbi": 10.0, "frontend.tx_backoff_db": 8.0}


def trapz(y, x):
    """numpy 1.x has only trapz, 2.x renames it trapezoid (the declared floor is 1.26)."""
    import numpy as np

    return (getattr(np, "trapezoid", None) or np.trapz)(y, x)


@pytest.fixture(scope="session")
def cfg60():
    from fmcw_radar.config import load_config

    return load_config(CONFIG)
