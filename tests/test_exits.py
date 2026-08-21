from daytrade.bars import Bar
from daytrade.exits import exit_for_bar


def test_long_stop_and_target():
    pos = {"side": "long", "stop": 95.0, "target": 108.0}
    assert exit_for_bar(Bar(1, 100, 100, 90, 96), pos, deadline_ms=10**12) == (95.0, "stop")
    assert exit_for_bar(Bar(1, 100, 110, 100, 109), pos, deadline_ms=10**12) == (108.0, "target")


def test_deadline_exit():
    pos = {"side": "long", "stop": 90.0, "target": 120.0}
    assert exit_for_bar(Bar(1, 100, 105, 99, 104), pos, deadline_ms=0) == (104.0, "deadline")
