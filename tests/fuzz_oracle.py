"""The checks every parser fuzz target applies, whatever it parses.

A fuzz target is only as good as its oracle. "It did not crash" catches a
fraction of what a hostile card can do; the rest is a parser that runs for a
minute, allocates a gigabyte, or returns an answer that is quietly wrong: a
frame rate of infinity that a report prints, or a verdict that says a file
matched when nobody hashed it. These helpers turn those into failures.

Ported from the shared oracle in markcopy's fuzzing strategy, cut down to what
a Python parser can get wrong.
"""

from __future__ import annotations

import dataclasses
import enum
import math
import time
import tracemalloc
from collections.abc import Callable, Mapping
from pathlib import PurePath
from typing import Any, TypeVar

from hypothesis import settings

T = TypeVar("T")

#: Per-input ceilings. Every input a target is fed is a few kilobytes, so a
#: parser that needs seconds or megabytes on one is doing something
#: proportional to a number it read from the input rather than to its length.
SECONDS = 3.0
MEGABYTES = 64


def scaled(examples: int) -> int:
    """An example budget that grows with the active profile.

    A test that pins `max_examples` overrides the profile, so a bare
    `@settings(max_examples=40)` stays at 40 under `--fuzz` and the soak never
    goes deeper on it. This keeps `examples` as the quick-run budget and
    multiplies it by however much larger the loaded profile is than the
    default 100.
    """
    return max(examples, examples * settings().max_examples // 100)


def bounded(fn: Callable[..., T], *args: Any,
            allowed: tuple[type[BaseException], ...] = (),
            seconds: float = SECONDS, megabytes: int = MEGABYTES,
            **kwargs: Any) -> T | None:
    """Call a parser and fail if it escapes its contract.

    Returns the result, or None when it raised one of `allowed`, the
    exceptions its callers are documented to catch. Anything else propagates
    and fails the test. Time and peak allocation are checked either way.
    """
    tracing = tracemalloc.is_tracing()
    if not tracing:
        tracemalloc.start()
    tracemalloc.reset_peak()
    started = time.perf_counter()
    try:
        return fn(*args, **kwargs)
    except allowed:
        return None
    finally:
        elapsed = time.perf_counter() - started
        _, peak = tracemalloc.get_traced_memory()
        if not tracing:
            tracemalloc.stop()
        assert elapsed < seconds, f"{fn.__name__} took {elapsed:.1f}s on one input"
        assert peak < megabytes * 2**20, (
            f"{fn.__name__} peaked at {peak / 2**20:.0f} MB on one input")


def assert_finite(value: Any, where: str = "result") -> None:
    """No float anywhere in `value` is NaN or infinite.

    A parser that reads a number has to decide what an absurd one means. Left
    undecided, `inf` reaches a report as text, or `round()` as an
    OverflowError, far from the field that held it.
    """
    if isinstance(value, float):
        assert math.isfinite(value), f"{where} is {value!r}"
    elif isinstance(value, (str, bytes, int, PurePath, enum.Enum)) or value is None:
        return
    elif dataclasses.is_dataclass(value) and not isinstance(value, type):
        for field in dataclasses.fields(value):
            assert_finite(getattr(value, field.name), f"{where}.{field.name}")
    elif isinstance(value, Mapping):
        for key, item in value.items():
            assert_finite(item, f"{where}[{key!r}]")
    elif isinstance(value, (list, tuple, set, frozenset)):
        for index, item in enumerate(value):
            assert_finite(item, f"{where}[{index}]")
