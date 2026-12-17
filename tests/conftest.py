"""Stub network-only packages so tests run offline without installing them."""
import os, sys, types
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
for name in ("yfinance", "nsepython", "pdfplumber"):
    sys.modules.setdefault(name, types.ModuleType(name))
