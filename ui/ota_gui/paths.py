"""Puts the fmlink and ota_sim repos on sys.path so ota_station.py and
its dependencies (fmlink_link, fmlink_fec, modulate, demodulate, ...)
can be imported directly, the same way ota_station.py itself already
expects to be run (from within its own directory - see its pyproject.toml,
which only lists a handful of its modules under py-modules and isn't
pip-installed today). Must run before any `import ota_station` etc.

This package lives in the fmlink repo's ui/ folder; ota_sim is expected
next to the fmlink checkout (both under the same parent directory).
Override with the FMLINK_SRC/OTA_SIM_SRC environment variables if yours
live elsewhere.
"""
import os
import sys
from pathlib import Path

_FMLINK_ROOT = Path(__file__).resolve().parents[2]     # fmlink/ui/ota_gui/paths.py

# OPENWAVE_SRC is the variable's name from before the FMlink rename.
FMLINK_SRC = Path(os.environ.get('FMLINK_SRC') or os.environ.get('OPENWAVE_SRC')
                  or _FMLINK_ROOT)
OTA_SIM_SRC = Path(os.environ.get('OTA_SIM_SRC', _FMLINK_ROOT.parent / 'ota_sim'))


def install():
    for src in (FMLINK_SRC, OTA_SIM_SRC):
        if not src.is_dir():
            raise RuntimeError(
                f"expected {src} to exist - set FMLINK_SRC/OTA_SIM_SRC if your "
                f"ota_sim checkout isn't next to fmlink")
        path_str = str(src)
        if path_str not in sys.path:
            sys.path.insert(0, path_str)
