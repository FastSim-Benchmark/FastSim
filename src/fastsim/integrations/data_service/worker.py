"""Restart an interrupted upload journal with python -m fastsim.integrations.data_service.worker PATH."""

import sys
from pathlib import Path

from .outputs import recover_uploads, work

if __name__ == "__main__":
    if sys.argv[1:] == ["--recover"]:
        recover_uploads()
    else:
        work(Path(sys.argv[1]))
