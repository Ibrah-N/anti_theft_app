#!/usr/bin/env python3
"""See docs/PKI.md. Run:  python tools/pki/create_root_ca.py --help"""

import sys

from cli import create_root_main

if __name__ == "__main__":
    sys.exit(create_root_main())
