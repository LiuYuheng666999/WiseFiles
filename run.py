from pathlib import Path
import sys

# The embedded Windows runtime fixes sys.path in its ._pth file.
# Load this launcher’s source tree before any package beside that runtime.
source = str(Path(__file__).resolve().parent)
if sys.path[0] != source:
    sys.path.insert(0, source)

from wise.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main())
