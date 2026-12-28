#!/usr/bin/env python3
"""Offline download fixture for the piped installer."""

import os
from pathlib import Path
import shutil
import sys


url = sys.argv[2]
target = Path(sys.argv[sys.argv.index("-o") + 1])
if url.startswith("https://codeload.github.com/"):
    shutil.copyfile(os.environ["FAKE_ARCHIVE"], target)
else:
    raise SystemExit("Unexpected download: " + url)
