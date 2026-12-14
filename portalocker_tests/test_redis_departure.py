"""A probe spoiled by a subscriber that left does not end a waiter's turn.

A writer that backs off leaves the channel late: its worker thread stays
subscribed until its poll returns, and the ping of a peer's probe is
what wakes it, so it answers and leaves inside that probe. The peer saw
every reply and a count that dropped. When the peer reacted by backing
off too, two writers could take turns spoiling each other's probes until
both timed out with nobody holding the channel. A probe that ends short
because somebody left therefore keeps the waiter subscribed, and the
confirm of a promotion counts again at once instead of waiting a round.
"""

from __future__ import annotations

import random
import typing

import fakeredis
import pytest
from redis import client

from portalocker import constants, redis


def _subscribed_writer() -> tuple[redis.RedisLock, client.Redis]:
    """Return an exclusive writer subscribed to a fresh channel."""
    connection: client.Redis = fakeredis.FakeStrictRedis(
        server=fakeredis.FakeServer(),
        decode_responses=True,
    )
    lock: redis.RedisLock = redis.RedisLock(
        str(random.random()),
        connection=connection,
        flags=constants.LockFlags.EXCLUSIVE,
    )
    command: client.Redis = lock.get_connection()
    assert lock._try_subscribe(command)
    return lock, command


def test_waiter_keeps_its_subscription_after_a_departure() -> None:
    """An unelected writer whose probe saw somebody leave stays put."""
    lock, _command = _subscribed_writer()
    try:
        lock._probe_saw_departure = True
        assert not lock._resolve_lock_holders(None, fail_when_locked=False)
        assert lock.pubsub is not None
        assert lock._probe_saw_departure is False
    finally:
        lock.release()


def test_waiter_still_backs_off_after_an_arrival() -> None:
    """A probe spoiled by somebody joining keeps the old back-off."""
    lock, _command = _subscribed_writer()
    try:
        lock._probe_saw_departure = False
        assert not lock._resolve_lock_holders(None, fail_when_locked=False)
        assert lock.pubsub is None
    finally:
        lock.release()


def test_probe_records_a_departure_and_not_an_arrival(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a count that dropped is recorded as a departure."""
    lock, command = _subscribed_writer()
    try:
        holders: dict[str, redis.RedisLockHolder] = {}
        monkeypatch.setattr(lock, '_get_subscriber_count', lambda _c: 1)
        assert lock._conclude_probe(command, holders, 2, reap=False) is None
        assert lock._probe_saw_departure is True

        lock._probe_saw_departure = False
        monkeypatch.setattr(lock, '_get_subscriber_count', lambda _c: 3)
        assert lock._conclude_probe(command, holders, 2, reap=False) is None
        assert lock._probe_saw_departure is False
    finally:
        lock.release()


def test_each_probe_starts_without_a_departure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A departure of an earlier probe does not carry over to the next."""
    lock, command = _subscribed_writer()
    try:
        lock._probe_saw_departure = True
        monkeypatch.setattr(lock, '_get_subscriber_count', lambda _c: 2)
        lock._collect_lock_holders(command, 1, 0.05, reap=False)
        assert lock._probe_saw_departure is False
    finally:
        lock.release()


def test_confirm_counts_again_at_once_after_a_departure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rival that left during the confirm probe confirms the promotion.

    The budget here is a single round, so a confirm that waited a round
    before counting again would demote.
    """
    lock, command = _subscribed_writer()
    try:
        counts: list[int] = [2, 1]
        monkeypatch.setattr(
            lock,
            '_get_subscriber_count',
            lambda _c: counts.pop(0) if counts else 1,
        )

        def spoiled_probe(*_args: typing.Any, **_kwargs: typing.Any) -> None:
            lock._probe_saw_departure = True

        monkeypatch.setattr(lock, '_collect_lock_holders', spoiled_probe)

        def one_round(
            _timeout: float | None,
            _check_interval: float | None,
        ) -> typing.Iterator[int]:
            yield 0

        monkeypatch.setattr(lock, '_timeout_generator', one_round)
        lock.mode = redis.RedisLockMode.EXCLUSIVE

        assert lock._confirm_exclusive_promotion(command, False)
        assert lock.mode is redis.RedisLockMode.EXCLUSIVE
        assert lock.pubsub is not None
    finally:
        lock.release()


def test_confirm_recount_that_finds_a_rival_does_not_confirm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A departure with a rival still counted leaves the round undecided.

    Somebody left, but the recount still sees two subscribers, so the
    promotion is not confirmed by it and a budget of one round demotes.
    """
    lock, command = _subscribed_writer()
    try:
        monkeypatch.setattr(lock, '_get_subscriber_count', lambda _c: 2)

        def spoiled_probe(*_args: typing.Any, **_kwargs: typing.Any) -> None:
            lock._probe_saw_departure = True

        monkeypatch.setattr(lock, '_collect_lock_holders', spoiled_probe)

        def one_round(
            _timeout: float | None,
            _check_interval: float | None,
        ) -> typing.Iterator[int]:
            yield 0

        monkeypatch.setattr(lock, '_timeout_generator', one_round)
        lock.mode = redis.RedisLockMode.EXCLUSIVE

        assert not lock._confirm_exclusive_promotion(command, False)
        assert lock.mode is redis.RedisLockMode.PENDING
        assert lock._probe_saw_departure is False
    finally:
        lock.release()


def test_confirm_still_demotes_when_nobody_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A confirm spoiled by an arrival is not confirmed by a recount."""
    lock, command = _subscribed_writer()
    try:
        monkeypatch.setattr(lock, '_get_subscriber_count', lambda _c: 2)

        def spoiled_probe(*_args: typing.Any, **_kwargs: typing.Any) -> None:
            lock._probe_saw_departure = False

        monkeypatch.setattr(lock, '_collect_lock_holders', spoiled_probe)

        def one_round(
            _timeout: float | None,
            _check_interval: float | None,
        ) -> typing.Iterator[int]:
            yield 0

        monkeypatch.setattr(lock, '_timeout_generator', one_round)
        lock.mode = redis.RedisLockMode.EXCLUSIVE

        assert not lock._confirm_exclusive_promotion(command, False)
        assert lock.mode is redis.RedisLockMode.PENDING
    finally:
        lock.release()
