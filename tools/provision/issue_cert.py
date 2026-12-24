#!/usr/bin/env python3
"""See docs/PROVISIONING.md. Run:  python tools/provision/issue_cert.py --help"""

import sys

from issuer import main

if __name__ == "__main__":
    sys.exit(main())
