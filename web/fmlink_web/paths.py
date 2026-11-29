"""Puts the fmlink repo (this package lives in its web/ folder) and the
ota_sim checkout on sys.path, so ota_station and its modules import
directly (fmlink isn't pip-installed). Must run before importing any of
them.

ota_sim is expected next to the fmlink checkout (both under the same
parent directory); override with the FMLINK_SRC / OTA_SIM_SRC environment
variables.
"""
import os
import sys
from pathlib import Path

_FMLINK_ROOT = Path(__file__).resolve().parents[2]     # fmlink/web/fmlink_web/paths.py

# OPENWAVE_SRC is the variable's name from before the FMlink rename.
FMLINK_SRC = Path(os.environ.get('FMLINK_SRC') or os.environ.get('OPENWAVE_SRC')
                  or _FMLINK_ROOT)
OTA_SIM_SRC = Path(os.environ.get('OTA_SIM_SRC', _FMLINK_ROOT.parent / 'ota_sim'))


def install():
    for src in (FMLINK_SRC, OTA_SIM_SRC):
        if not src.is_dir():
            raise RuntimeError(f"expected {src} to exist - set FMLINK_SRC / OTA_SIM_SRC if your "
                               f"ota_sim checkout isn't next to fmlink")
        if str(src) not in sys.path:
            sys.path.insert(0, str(src))
