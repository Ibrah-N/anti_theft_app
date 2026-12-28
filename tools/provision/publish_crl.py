#!/usr/bin/env python3
"""See docs/REVOCATION.md. Run:  python tools/provision/publish_crl.py --help"""

import sys

from publisher import main

if __name__ == "__main__":
    sys.exit(main())
