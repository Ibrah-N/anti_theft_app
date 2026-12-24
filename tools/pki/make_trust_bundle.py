#!/usr/bin/env python3
"""See docs/PKI.md. Run:  python tools/pki/make_trust_bundle.py --help"""

import sys

from cli import trust_bundle_main

if __name__ == "__main__":
    sys.exit(trust_bundle_main())
