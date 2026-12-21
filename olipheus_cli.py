"""Run the OrpheusDL CLI (orpheus.py) with Discus Downloader patches applied.

Usage: python olipheus_cli.py [orpheus.py arguments]
Finds orpheus.py next to this file, or at the ORPHEUS_PY environment variable.
"""
import os
import runpy
import sys

here = os.path.dirname(os.path.abspath(__file__))
orpheus_py = os.environ.get("ORPHEUS_PY", os.path.join(here, "orpheus.py"))
sys.path.insert(0, here)
sys.path.insert(0, os.path.dirname(orpheus_py))

import olipheus_patches  # noqa: E402

olipheus_patches.apply()
sys.argv = [orpheus_py, *sys.argv[1:]]
runpy.run_path(orpheus_py, run_name="__main__")
