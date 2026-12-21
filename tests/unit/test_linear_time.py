"""The retry rules of the shared timing check (#99), with scripted times instead of a clock."""

from collections.abc import Callable, Iterator

import pytest

from tests.support import linear_time
from tests.support.linear_time import ATTEMPTS, MAX_RATIO, nonlinear

LINEAR = (0.010, 0.040)  # small, large
QUADRATIC = (0.010, 0.160)


def scripted(monkeypatch: pytest.MonkeyPatch, screen: tuple[float, float], *full: tuple[float, float]) -> list[str]:
    """`best_time` answers `screen`, then one pair per full measurement; returns the log of what was measured."""
    log: list[str] = []
    pairs: Iterator[tuple[float, float]] = iter(full)
    pending: list[float] = []

    def best_time(call: Callable[[str], object], text: str, repeat: int, runs: int = linear_time.RUNS) -> float:
        if runs == linear_time.SCREEN_RUNS:
            log.append("screen")
            return screen[len(text) > 1]
        if runs == 1:  # the calibration of the repeat count
            return screen[0]
        if not pending:
            log.append("full")
            pending.extend(next(pairs))
        return pending.pop(0)

    monkeypatch.setattr(linear_time, "best_time", best_time)
    return log


def check(max_ratio: float = MAX_RATIO) -> tuple[float, float] | None:
    return nonlinear(len, lambda size: "x" * size, 1, max_ratio)


def test_a_case_within_the_bound_costs_no_full_measurement(monkeypatch: pytest.MonkeyPatch) -> None:
    log = scripted(monkeypatch, LINEAR)
    assert check() is None
    assert "full" not in log


def test_a_large_input_under_the_minimum_sample_is_not_judged(monkeypatch: pytest.MonkeyPatch) -> None:
    log = scripted(monkeypatch, (0.0001, linear_time.MIN_SAMPLE_SECONDS))
    assert check() is None
    assert "full" not in log


@pytest.mark.parametrize("noisy", range(ATTEMPTS))
def test_noise_is_retried(monkeypatch: pytest.MonkeyPatch, noisy: int) -> None:
    log = scripted(monkeypatch, QUADRATIC, *[QUADRATIC] * noisy, LINEAR)
    assert check() is None
    assert log.count("full") == noisy + 1


def test_a_quadratic_case_fails_every_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    log = scripted(monkeypatch, QUADRATIC, *[QUADRATIC] * ATTEMPTS)
    assert check() == QUADRATIC
    assert log.count("full") == ATTEMPTS


def test_the_bound_of_the_caller_decides_in_the_screen_and_in_every_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    between = (0.010, 0.070)  # 7x for a 4x input
    log = scripted(monkeypatch, between)
    assert check() is None  # the default 8x
    assert "full" not in log
    log = scripted(monkeypatch, between, *[between] * ATTEMPTS)
    assert check(max_ratio=6.25) == between
    assert log.count("full") == ATTEMPTS
