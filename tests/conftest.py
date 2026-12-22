"""Let pytest collect the unittest modules, which import helpers by bare name.

The canonical runner is ``python -B -m unittest discover -s tests``; pytest does
not add this directory to sys.path on its own.
"""
import sys
from pathlib import Path

TESTS = Path(__file__).resolve().parent
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))
