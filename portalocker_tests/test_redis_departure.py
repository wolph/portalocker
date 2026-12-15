"""A probe spoiled by a subscriber that left does not end a waiter's turn.

A writer that backs off leaves the channel late: its worker thread stays
subscribed until its poll returns, and the ping of a peer's probe is
what wakes it, so it answers and leaves inside that probe. The peer saw
every reply and a count that dropped. When the peer reacted by backing
off too, two writers could take turns spoiling each other's probes until
both timed out with nobody holding the channel. A probe that ends short
because somebody left is therefore run again at once, with the waiter
still subscribed, a few times per attempt and only while the deadline
allows. A waiter never sleeps on the channel unelected: when the retries
are spent it backs off as before. The confirm of a promotion counts
again at once instead of waiting a round.
"""

from __future__ import annotations

import json
import random
import time
import typing

import fakeredis
import pytest
from redis import client

from portalocker import constants, exceptions, redis


def _subscribed_writer(
    flags: constants.LockFlags = constants.LockFlags.EXCLUSIVE,
) -> tuple[redis.RedisLock, client.Redis]:
    """Return a lock subscribed to a fresh channel."""
    connection: client.Redis = fakeredis.FakeStrictRedis(
        server=fakeredis.FakeServer(),
        decode_responses=True,
    )
    lock: redis.RedisLock = redis.RedisLock(
        str(random.random()),
        connection=connection,
        flags=flags,
    )
    command: client.Redis = lock.get_connection()
    assert lock._try_subscribe(command)
    return lock, command


_FLAGS: list[constants.LockFlags] = [
    constants.LockFlags.EXCLUSIVE,
    constants.LockFlags.SHARED,
]


@pytest.mark.parametrize('flags', _FLAGS, ids=['writer', 'reader'])
def test_departure_asks_for_a_probe_at_once(
    flags: constants.LockFlags,
) -> None:
    """A probe spoiled by a departure keeps the lock for a retry at once."""
    lock, _command = _subscribed_writer(flags)
    try:
        lock._probe_saw_departure = True
        lock._departure_retries = 1
        assert not lock._resolve_lock_holders(None, fail_when_locked=False)
        assert lock.pubsub is not None
        assert lock._retry_at_once is True
        assert lock._departure_retries == 0
        assert lock._probe_saw_departure is False
    finally:
        lock.release()


@pytest.mark.parametrize('flags', _FLAGS, ids=['writer', 'reader'])
def test_departure_with_no_retries_left_backs_off(
    flags: constants.LockFlags,
) -> None:
    """With the retries spent a departure ends in the old back-off."""
    lock, _command = _subscribed_writer(flags)
    try:
        lock._probe_saw_departure = True
        lock._departure_retries = 0
        assert not lock._resolve_lock_holders(None, fail_when_locked=False)
        assert lock.pubsub is None
        assert lock._retry_at_once is False
    finally:
        lock.release()


def test_waiter_still_backs_off_after_an_arrival() -> None:
    """A probe spoiled by somebody joining keeps the old back-off."""
    lock, _command = _subscribed_writer()
    try:
        lock._probe_saw_departure = False
        lock._departure_retries = 1
        assert not lock._resolve_lock_holders(None, fail_when_locked=False)
        assert lock.pubsub is None
        assert lock._retry_at_once is False
    finally:
        lock.release()


def _departing_probes(
    lock: redis.RedisLock,
    monkeypatch: pytest.MonkeyPatch,
    outcomes: list[bool],
) -> list[int]:
    """Replace the probe with one that reports a departure until it wins.

    Each call pops the next outcome. A False outcome goes through the
    real decision with a probe spoiled by a departure, so the retry
    bookkeeping is the library's own. Returns the list of calls made.
    """
    calls: list[int] = []

    def probe_and_decide(_connection: typing.Any, fail: bool) -> bool:
        calls.append(len(calls))
        if outcomes.pop(0):
            return True
        lock._probe_saw_departure = True
        return lock._resolve_lock_holders(None, fail)

    monkeypatch.setattr(lock, '_probe_and_decide', probe_and_decide)
    return calls


def test_attempt_probes_again_at_once_after_a_departure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The retry runs inside one attempt.

    `acquire` sleeps only between attempts, so three probes inside one
    `_acquire_attempt` call are three probes without a sleep.
    """
    lock, command = _subscribed_writer()
    try:
        calls: list[int] = _departing_probes(
            lock, monkeypatch, [False, False, True]
        )
        deadline: float = time.monotonic() + 60
        assert lock._acquire_attempt(command, False, deadline)
        assert calls == [0, 1, 2]
    finally:
        monkeypatch.undo()
        lock.release()


def test_attempt_backs_off_when_the_retries_are_spent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lock that never gets a clean probe does not stay subscribed."""
    lock, command = _subscribed_writer()
    try:
        calls: list[int] = _departing_probes(
            lock, monkeypatch, [False] * (redis._DEPARTURE_RETRIES + 1)
        )
        deadline: float = time.monotonic() + 60
        assert not lock._acquire_attempt(command, False, deadline)
        assert len(calls) == redis._DEPARTURE_RETRIES + 1
        assert lock.pubsub is None
    finally:
        monkeypatch.undo()
        lock.release()


@pytest.mark.parametrize('deadline', [None, -1.0], ids=['none', 'passed'])
def test_attempt_without_time_left_backs_off_after_one_probe(
    monkeypatch: pytest.MonkeyPatch,
    deadline: float | None,
) -> None:
    """``acquire(timeout=0)`` stays one probe, as on 4.4.2."""
    lock, command = _subscribed_writer()
    try:
        calls: list[int] = _departing_probes(lock, monkeypatch, [False, True])
        assert not lock._acquire_attempt(command, False, deadline)
        assert calls == [0]
        assert lock.pubsub is None
        assert lock._retry_at_once is False
    finally:
        monkeypatch.undo()
        lock.release()


def test_acquire_with_timeout_zero_makes_one_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-blocking acquire spoiled by a departure is not retried."""
    lock, _command = _subscribed_writer()
    lock.release()
    calls: list[int] = _departing_probes(lock, monkeypatch, [False, True])
    with pytest.raises(exceptions.AlreadyLocked):
        lock.acquire(timeout=0)
    assert calls == [0]
    assert lock.pubsub is None


def test_acquire_with_time_left_probes_again_inside_one_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`acquire` hands its deadline to the attempt, which retries at once."""
    lock, _command = _subscribed_writer()
    lock.release()
    calls: list[int] = _departing_probes(lock, monkeypatch, [False, True])
    attempts: list[int] = []
    attempt = lock._acquire_attempt

    def counted_attempt(connection: typing.Any, fail: bool) -> bool:
        attempts.append(len(attempts))
        return attempt(connection, fail)

    monkeypatch.setattr(lock, '_acquire_attempt', counted_attempt)
    try:
        assert lock.acquire(timeout=5) is lock
        assert calls == [0, 1]
        assert attempts == [0]
        assert lock._attempt_deadline is None
    finally:
        monkeypatch.undo()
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


class _ScriptedPubSub:
    """A response subscription that plays back a fixed list of frames."""

    def __init__(self, frames: list[dict[str, typing.Any]]) -> None:
        self.frames: list[dict[str, typing.Any]] = list(frames)

    def subscribe(self, *_channels: str) -> None:
        pass

    def get_message(
        self, timeout: float = 0.0
    ) -> dict[str, typing.Any] | None:
        return self.frames.pop(0) if self.frames else None

    def close(self) -> None:
        pass


@pytest.mark.parametrize(
    ('recount', 'departure'),
    [(1, True), (3, False)],
    ids=['left', 'joined'],
)
def test_probe_records_a_departure_while_replies_come_in(
    monkeypatch: pytest.MonkeyPatch,
    recount: int,
    departure: bool,
) -> None:
    """A count that moves while replies are missing is recorded by sign.

    The reply loop gives up as soon as the count moves, before the probe
    concludes, so it records the direction itself.
    """
    lock, command = _subscribed_writer()
    try:
        reply: dict[str, typing.Any] = {
            'type': 'message',
            'data': json.dumps(
                {
                    'holder_id': 'h-b',
                    'mode': 'shared',
                    'protocol': redis.REDIS_LOCK_PROTOCOL_VERSION,
                    'elected': False,
                }
            ),
        }
        frames: list[dict[str, typing.Any]] = [
            {'type': 'subscribe', 'data': 1},
            reply,
        ]
        monkeypatch.setattr(
            lock, '_get_pubsub', lambda _c: _ScriptedPubSub(frames)
        )
        counts: list[int] = [2]
        monkeypatch.setattr(
            lock,
            '_get_subscriber_count',
            lambda _c: counts.pop(0) if counts else recount,
        )
        monkeypatch.setattr(command, 'publish', lambda *_a, **_k: 0)
        assert lock._collect_lock_holders(command, 2, 0.05, reap=False) is None
        assert lock._probe_saw_departure is departure
    finally:
        monkeypatch.undo()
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


def _record(
    holder_id: str, mode: redis.RedisLockMode
) -> redis.RedisLockHolder:
    return redis.RedisLockHolder(
        holder_id=holder_id,
        mode=mode,
        legacy=False,
        elected=False,
    )


def _confirm_setup(
    monkeypatch: pytest.MonkeyPatch,
    counts: list[int],
    replies: list[list[tuple[str, redis.RedisLockMode]] | None],
) -> tuple[redis.RedisLock, typing.Any, list[int]]:
    """A promoted writer whose confirm sees scripted counts and probes.

    Each reply lists (holder id, mode) pairs, with ``'own'`` for this
    lock's own id. A `None` reply spoils the probe with a departure. The
    confirm gets a budget of one round, so a round that ends
    inconclusive demotes.
    """
    lock, command = _subscribed_writer()
    probed: list[int] = []
    monkeypatch.setattr(
        lock,
        '_get_subscriber_count',
        lambda _c: counts.pop(0) if counts else 1,
    )

    def probe(
        _c: typing.Any, expected: int, *_a: typing.Any, **_k: typing.Any
    ) -> list[redis.RedisLockHolder] | None:
        probed.append(expected)
        reply = replies.pop(0)
        if reply is None:
            lock._probe_saw_departure = True
            return None
        return [
            _record(lock.holder_id if name == 'own' else name, mode)
            for name, mode in reply
        ]

    monkeypatch.setattr(lock, '_collect_lock_holders', probe)

    def one_round(
        _timeout: float | None,
        _check_interval: float | None,
    ) -> typing.Iterator[int]:
        yield 0

    monkeypatch.setattr(lock, '_timeout_generator', one_round)
    lock.mode = redis.RedisLockMode.EXCLUSIVE
    return lock, command, probed


def test_confirm_probes_again_at_once_after_a_departure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A departure seen by the confirm probe is probed again in the round.

    The count after the departure is one, which the confirm does not
    take on trust: the second probe hears this lock's own reply, and
    that confirms.
    """
    lock, command, probed = _confirm_setup(
        monkeypatch,
        [2, 1],
        [None, [('own', redis.RedisLockMode.EXCLUSIVE)]],
    )
    try:
        assert lock._confirm_exclusive_promotion(command, False)
        assert probed == [2, 1]
    finally:
        monkeypatch.undo()
        lock.release()


def test_confirm_after_a_departure_without_its_own_reply_demotes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A probe run again without this lock's own reply confirms nothing.

    The departure was this lock's own subscription, so only the rival
    answers the second probe.
    """
    lock, command, probed = _confirm_setup(
        monkeypatch,
        [2, 1],
        [None, [('z' * 32, redis.RedisLockMode.PENDING)]],
    )
    try:
        assert not lock._confirm_exclusive_promotion(command, False)
        assert probed == [2, 1]
        assert lock.mode is redis.RedisLockMode.PENDING
    finally:
        monkeypatch.undo()
        lock.release()


def test_confirm_after_a_departure_with_nobody_left_demotes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A count of zero proves this lock's own subscription is gone."""
    lock, command, probed = _confirm_setup(monkeypatch, [2, 0], [None])
    try:
        assert not lock._confirm_exclusive_promotion(command, False)
        assert probed == [2]
        assert lock.mode is redis.RedisLockMode.PENDING
    finally:
        monkeypatch.undo()
        lock.release()


def test_confirm_with_nobody_counted_demotes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A first count of zero is no proof of being alone.

    This lock is subscribed while it confirms, so a count of zero means
    its own subscription is gone. On 4.4.2 the round confirmed.
    """
    lock, command, probed = _confirm_setup(monkeypatch, [0], [])
    try:
        assert not lock._confirm_exclusive_promotion(command, False)
        assert probed == []
        assert lock.mode is redis.RedisLockMode.PENDING
    finally:
        monkeypatch.undo()
        lock.release()


def test_confirm_probes_again_at_most_the_retry_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Departures in every probe stop after `_DEPARTURE_RETRIES` probes."""
    spoiled: int = redis._DEPARTURE_RETRIES + 1
    lock, command, probed = _confirm_setup(
        monkeypatch, [2] * spoiled, [None] * spoiled
    )
    try:
        assert not lock._confirm_exclusive_promotion(command, False)
        assert len(probed) == spoiled
    finally:
        monkeypatch.undo()
        lock.release()


def test_retry_after_a_departure_skips_the_fast_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A count of one during a retry is probed, never taken on trust."""
    lock, command = _subscribed_writer()
    try:
        monkeypatch.setattr(lock, '_get_subscriber_count', lambda _c: 1)
        probed: list[int] = []

        def probe(
            _c: typing.Any, expected: int, *_a: typing.Any, **_k: typing.Any
        ) -> list[redis.RedisLockHolder]:
            probed.append(expected)
            return [_record('rival', redis.RedisLockMode.EXCLUSIVE)]

        monkeypatch.setattr(lock, '_collect_lock_holders', probe)
        lock._departure_retry_running = True
        assert not lock._probe_and_decide(command, False)
        assert probed == [1]
        assert lock.mode is redis.RedisLockMode.PENDING
        assert lock.pubsub is None
    finally:
        lock._departure_retry_running = False
        monkeypatch.undo()
        lock.release()


def test_retry_without_its_own_reply_backs_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retried probe that lacks this lock's reply decides nothing.

    The departure was this lock's own subscription: the only subscriber
    left is another reader, which this reader would otherwise take for
    compatible company and hold the lock without a live subscription.
    """
    lock, command = _subscribed_writer(constants.LockFlags.SHARED)
    try:
        monkeypatch.setattr(lock, '_get_subscriber_count', lambda _c: 1)
        monkeypatch.setattr(
            lock,
            '_collect_lock_holders',
            lambda *_a, **_k: [_record('reader', redis.RedisLockMode.SHARED)],
        )
        lock._departure_retry_running = True
        assert not lock._probe_and_decide(command, False)
        assert lock.pubsub is None
    finally:
        lock._departure_retry_running = False
        monkeypatch.undo()
        lock.release()


def test_retry_with_its_own_reply_takes_the_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retried probe that hears this lock alone grants as usual."""
    lock, command = _subscribed_writer(constants.LockFlags.SHARED)
    try:
        monkeypatch.setattr(lock, '_get_subscriber_count', lambda _c: 1)
        monkeypatch.setattr(
            lock,
            '_collect_lock_holders',
            lambda *_a, **_k: [
                _record(lock.holder_id, redis.RedisLockMode.SHARED)
            ],
        )
        lock._departure_retry_running = True
        assert lock._probe_and_decide(command, False)
        assert lock.pubsub is not None
    finally:
        lock._departure_retry_running = False
        monkeypatch.undo()
        lock.release()


def test_attempt_marks_only_the_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first probe of an attempt may take the fast path, a retry not."""
    lock, command = _subscribed_writer()
    try:
        seen: list[bool] = []
        outcomes: list[bool] = [False, True]

        def probe_and_decide(_connection: typing.Any, fail: bool) -> bool:
            seen.append(lock._departure_retry_running)
            if outcomes.pop(0):
                return True
            lock._probe_saw_departure = True
            return lock._resolve_lock_holders(None, fail)

        monkeypatch.setattr(lock, '_probe_and_decide', probe_and_decide)
        deadline: float = time.monotonic() + 60
        assert lock._acquire_attempt(command, False, deadline)
        assert seen == [False, True]
        assert lock._departure_retry_running is False
    finally:
        monkeypatch.undo()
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
