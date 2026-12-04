"""Runs Tools/hermes-agent/tests inside the core Tools CI step (#212-#215).

The core step collects only Tools/test_*.py, so the bridge's grant, T1, ledger and transport contracts
ran nowhere before this file. ``load_tests`` hands unittest the whole directory, so new bridge tests are
picked up without editing this file or the workflow.
"""
import sys
import unittest
from pathlib import Path

BRIDGE_TESTS = Path(__file__).resolve().parent / "hermes-agent" / "tests"


def load_tests(loader: unittest.TestLoader, standard_tests, pattern):
    sys.path.insert(0, str(BRIDGE_TESTS))
    suite = loader.discover(str(BRIDGE_TESTS), pattern="test_*.py", top_level_dir=str(BRIDGE_TESTS))
    if suite.countTestCases() < 25:
        raise RuntimeError(f"expected at least 25 Hermes agent bridge tests, found {suite.countTestCases()}")
    return suite
