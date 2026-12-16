"""PRO-IDS B4.5.3A - Per-request M3 timing."""

from contextvars import ContextVar
from time import perf_counter_ns

_CURRENT = ContextVar(
    "proids_m3_profile",
    default=None,
)


def begin_profile():
    data = {}
    token = _CURRENT.set(data)
    return token, data


def end_profile(token):
    _CURRENT.reset(token)


def profile_start():
    if _CURRENT.get() is None:
        return None

    return perf_counter_ns()


def profile_end(name, started):
    if started is None:
        return

    ended = perf_counter_ns()

    data = _CURRENT.get()

    if data is None:
        return

    elapsed = (ended - started) / 1_000_000.0

    data[name] = data.get(name, 0.0) + elapsed
