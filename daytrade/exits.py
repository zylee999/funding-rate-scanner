"""Shared exit logic for backtest and paper positions."""
from __future__ import annotations

from .bars import Bar


def exit_for_bar(bar: Bar, pos: dict, deadline_ms: int) -> tuple[float | None, str]:
    if bar.ts >= deadline_ms:
        return bar.close, "deadline"

    side = pos["side"]
    if side == "long":
        if bar.low <= pos["stop"]:
            return min(pos["stop"], bar.open), "stop"
        if bar.high >= pos["target"]:
            return max(pos["target"], bar.open), "target"
    else:
        if bar.high >= pos["stop"]:
            return max(pos["stop"], bar.open), "stop"
        if bar.low <= pos["target"]:
            return min(pos["target"], bar.open), "target"
    return None, ""
