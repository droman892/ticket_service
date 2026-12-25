"""The fixed-window limiter on its own, driven by a fake clock so no test
sleeps."""

import pytest

from src.core.rate_limit import FixedWindowLimiter, RateLimit, parse_rate_limit


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _limiter(limit: int = 3, window: float = 60, max_keys: int = 100) -> tuple[FixedWindowLimiter, FakeClock]:
    clock = FakeClock()
    return FixedWindowLimiter(RateLimit(limit, window), clock=clock, max_keys=max_keys), clock


def test_requests_up_to_the_limit_are_allowed_and_the_next_one_is_refused() -> None:
    limiter, _ = _limiter(limit=3)

    assert [limiter.hit("k") for _ in range(3)] == [None, None, None]
    assert limiter.hit("k") == 60


def test_retry_after_counts_down_to_the_end_of_the_window_and_is_never_zero() -> None:
    limiter, clock = _limiter(limit=1, window=60)
    limiter.hit("k")

    clock.advance(20.5)
    assert limiter.hit("k") == 40

    clock.advance(39.4)
    assert limiter.hit("k") == 1


def test_a_refused_request_does_not_extend_the_window() -> None:
    limiter, clock = _limiter(limit=1, window=60)
    limiter.hit("k")
    for _ in range(50):
        limiter.hit("k")

    clock.advance(60)

    assert limiter.hit("k") is None


def test_the_count_starts_again_when_the_window_ends() -> None:
    limiter, clock = _limiter(limit=2, window=60)
    limiter.hit("k")
    limiter.hit("k")
    assert limiter.hit("k") is not None

    clock.advance(60)

    assert limiter.hit("k") is None
    assert limiter.hit("k") is None
    assert limiter.hit("k") is not None


def test_each_key_has_its_own_count() -> None:
    limiter, _ = _limiter(limit=1)
    limiter.hit("a")

    assert limiter.hit("a") is not None
    assert limiter.hit("b") is None


def test_expired_keys_are_evicted_so_memory_stays_bounded() -> None:
    limiter, clock = _limiter(limit=1, window=60)
    for i in range(50):
        limiter.hit(f"key-{i}")
    assert len(limiter) == 50

    clock.advance(60)
    limiter.hit("new")

    assert len(limiter) == 1


def test_a_full_table_drops_the_oldest_window_under_its_limit_instead_of_growing() -> None:
    limiter, clock = _limiter(limit=2, window=60, max_keys=3)
    limiter.hit("oldest")
    clock.advance(1)
    limiter.hit("b")
    limiter.hit("c")

    limiter.hit("d")

    assert len(limiter) == 3
    # The oldest window was dropped, so that key starts a fresh count.
    limiter.hit("oldest")
    assert limiter.hit("oldest") is None
    assert limiter.hit("oldest") is not None


def test_a_flood_of_new_keys_never_drops_a_window_that_has_reached_its_limit() -> None:
    # Otherwise anyone could reset a victim's count by sending enough
    # made-up usernames or emails to fill the table.
    limiter, clock = _limiter(limit=2, window=900, max_keys=10)
    limiter.hit("victim")
    limiter.hit("victim")
    assert limiter.hit("victim") is not None

    for i in range(1000):
        clock.advance(0.1)
        limiter.hit(f"flood-{i}")

    assert len(limiter) == 10
    assert limiter.hit("victim") is not None


def test_a_table_full_of_windows_at_their_limit_refuses_new_keys() -> None:
    limiter, clock = _limiter(limit=1, window=60, max_keys=3)
    for key in ("a", "b", "c"):
        limiter.hit(key)
    clock.advance(10)

    assert limiter.hit("new") == 50
    assert len(limiter) == 3

    clock.advance(50)

    assert limiter.hit("new") is None


def test_windows_at_their_limit_are_evicted_once_they_expire() -> None:
    limiter, clock = _limiter(limit=1, window=60)
    for i in range(20):
        limiter.hit(f"key-{i}")

    clock.advance(60)
    limiter.hit("new")

    assert len(limiter) == 1


def test_clear_forgets_one_key_and_keeps_the_others() -> None:
    limiter, _ = _limiter(limit=1)
    limiter.hit("a")
    limiter.hit("b")

    limiter.clear("a")

    assert limiter.hit("a") is None
    assert limiter.hit("b") is not None


def test_keys_are_not_stored_as_submitted() -> None:
    # A username or email is personal data, and an unbounded one would make
    # each entry as large as the request body allows.
    limiter, _ = _limiter(limit=2)
    limiter.hit("someone@example.com" * 1000)
    limiter.hit("other@example.com" * 1000)
    limiter.hit("other@example.com" * 1000)

    assert all(len(key) == 16 for key in [*limiter._open, *limiter._full])


def test_reset_forgets_every_count() -> None:
    limiter, _ = _limiter(limit=1)
    limiter.hit("k")

    limiter.reset()

    assert limiter.hit("k") is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("10/1m", RateLimit(10, 60)),
        ("5/1h", RateLimit(5, 3600)),
        ("3/30s", RateLimit(3, 30)),
        ("10/15m", RateLimit(10, 900)),
    ],
)
def test_a_limit_is_written_as_count_per_window(text: str, expected: RateLimit) -> None:
    assert parse_rate_limit(text) == expected


@pytest.mark.parametrize("text", ["", "10", "10/m", "0/1m", "10/0m", "-1/1m", "10/1d", "ten/1m", " 10/1m", "10/1m "])
def test_a_malformed_limit_is_refused(text: str) -> None:
    with pytest.raises(ValueError, match="COUNT/WINDOW"):
        parse_rate_limit(text)
