"""Allow ``python -m minime`` as an alias for the ``minime`` command."""

from __future__ import annotations

import sys

from minime.cli import main

if __name__ == "__main__":
    sys.exit(main())
