"""Make the scripts in eval/ importable (they are runnable scripts, not a package)."""

import sys
from pathlib import Path

EVAL = Path(__file__).resolve().parents[2] / "eval"
if str(EVAL) not in sys.path:
    sys.path.insert(0, str(EVAL))
