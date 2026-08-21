#!/usr/bin/env python3
"""Tests for ordinary vs blue-chip score exit floors (no live trading)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import autotrade


def test_unknown_entry_score_uses_ordinary_exit_floor():
    assert autotrade.score_exit_threshold(None) == autotrade.EXIT_MIN_SCORE


def test_ordinary_entry_score_has_drop_or_floor():
    assert autotrade.score_exit_threshold(60.0) == 50.0
    assert autotrade.score_exit_threshold(50.0) == autotrade.EXIT_MIN_SCORE


def test_low_score_blue_chip_entry_keeps_lower_floor():
    assert autotrade.score_exit_threshold(38.0) == autotrade.BLUE_CHIP_MIN_EXIT_SCORE


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-v"]))
