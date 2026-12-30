#!/usr/bin/env python3
"""Benchmark post-quantum signatures through OpenSSL. Run with --help for the commands."""
import sys

from pqcbench.cli import main

if __name__ == "__main__":
    sys.exit(main())
