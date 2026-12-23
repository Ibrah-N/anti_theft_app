#!/usr/bin/env python3
"""See docs/PKI.md. Run:  python tools/pki/verify_chain.py --help"""

import sys

from cli import verify_main

if __name__ == "__main__":
    sys.exit(verify_main())
