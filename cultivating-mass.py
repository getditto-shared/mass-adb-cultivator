#!/usr/bin/env python3
"""
Cultivating Mass - Batch provisioning for ATAK + Ditto

This wrapper allows running directly from a clone without installation.
For pip install, use: pip install cultivating-mass[all]
"""

import sys
from pathlib import Path

# Add src to path for running without install
sys.path.insert(0, str(Path(__file__).parent / "src"))

from cultivating_mass.cli import main

if __name__ == "__main__":
    main()
