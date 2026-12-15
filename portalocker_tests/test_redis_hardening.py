"""RedisLock hardening from the 2026 security audit (run-2).

Every test here pins one audit finding against a channel shared with a
lower-trust Redis client, exercised against ``fakeredis`` and, when a
live server answers, against that server too:

- finding 5: an undecodable or hostile frame on the lock channel must
  not revoke the held lock;
- finding 6: a copy of a held lock must never become a second owner of
  the subscription;
- finding 9: forged probe replies make a probe inconclusive instead of
  filling the expected subscriber count;
- finding 8: an unexplained silent subscriber is reported, once per
  acquire, instead of being retried in silence;
- finding 10: the self-check only passes on an echo the held
  subscription itself delivered;
- finding 4: a fenced grant is confirmed through the held subscription
  after the token is drawn;
- finding 17: a forked child gets its own holder identity.
"""

from __future__ import annotations

import _thread
import contextlib
import copy
import copyreg
import functools
import gc
import itertools
import json
import logging
import os
import pickle
import platform
import queue
import random
import signal
import threading
import time
import typing
import weakref

import fakeredis
import pytest
from redis import (
    client,
    exceptions as redis_exceptions,
)
from redis.connection import BlockingConnectionPool, ConnectionPool

import portalocker
from portalocker import exceptions, redis, utils

from . import test_redis as _shared
from .test_redis import (
    ConnectionFactory,
    _disable_ping_handler,
    _lost,
    _wait_for,
)


@pytest.fixture(autouse=True)
def set_redis_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same short timeouts ``test_redis.py`` runs with."""
    monkeypatch.setattr(utils, 'DEFAULT_TIMEOUT', 0.0001)
    monkeypatch.setattr(utils, 'DEFAULT_CHECK_INTERVAL', 0.0005)
    monkeypatch.setattr(redis, 'DEFAULT_UNAVAILABLE_TIMEOUT', 0.2)
    monkeypatch.setattr(redis, 'DEFAULT_THREAD_SLEEP_TIME', 0.01)
    monkeypatch.setattr(_thread, 'interrupt_main', lambda: None)


@pytest.fixture(params=['fakeredis', 'live'])
def redis_connection(request: pytest.FixtureRequest) -> ConnectionFactory:
    """A connection factory backed by fakeredis or a live server."""
    if request.param == 'live':
        _shared._ensure_live_redis_available(_shared._LIVE_REDIS)
        return _shared._live_redis_connection

    server: fakeredis.FakeServer = fakeredis.FakeServer()
    return lambda: fakeredis.FakeStrictRedis(
        server=server,
        decode_responses=True,
    )


def _fake_server_pair() -> tuple[client.Redis, client.Redis]:
    """Return a decoding and a raw-bytes client on one fake server."""
    server: fakeredis.FakeServer = fakeredis.FakeServer()
    decoding: client.Redis = fakeredis.FakeStrictRedis(
        server=server,
        decode_responses=True,
    )
    raw: client.Redis = fakeredis.FakeStrictRedis(server=server)
    return decoding, raw


# --- finding 5: undecodable frames ---------------------------------------


def _recording_lock() -> tuple[redis.RedisLock, list[tuple[str, str]]]:
    """Return a lock whose command connection records every publish."""
    decoding, _raw = _fake_server_pair()
    lock: redis.RedisLock = redis.RedisLock(
        str(random.random()),
        connection=decoding,
    )
    published: list[tuple[str, str]] = []

    def record_publish(channel: typing.Any, message: typing.Any) -> int:
        published.append((str(channel), str(message)))
        return 0

    setattr(decoding, 'publish', record_publish)  # noqa: B010
    return lock, published


@pytest.mark.parametrize(
    'data',
    ['1' * 4301, '[' * 100_000, 'x' * 100_000],
    ids=['int-limit', 'deep-nesting', 'huge-garbage'],
)
def test_channel_handler_is_total(data: str) -> None:
    """No frame on the lock channel may raise out of the ping handler."""
    lock, published = _recording_lock()

    lock.channel_handler({'type': 'message', 'data': data})

    assert published == []


def _seen_nonce(lock: redis.RedisLock) -> str | None:
    """Read the recorded ping nonce opaquely.

    mypy narrows ``lock._seen_ping_nonce`` on ``assert`` and keeps the
    narrowing across method calls, so a test that asserts ``None`` first
    and a value later would be flagged as unreachable. Reading through
    a function keeps the narrowing out of the caller's scope.
    """
    with lock._state_lock:
        return lock._seen_ping_nonce


def test_channel_handler_echoes_only_a_string_nonce() -> None:
    """A ping is answered either way, and only a string nonce is echoed.

    The frames go through `_on_channel_message`, the callback the
    subscription registers: it records the nonce a check is waiting for
    and then hands the frame to the public `channel_handler`.
    """
    lock, published = _recording_lock()
    with lock._state_lock:
        lock._expected_ping_nonce = 'abc'

    lock._on_channel_message(
        {
            'type': 'message',
            'data': json.dumps({'response_channel': 'r', 'nonce': 7}),
        }
    )
    assert _seen_nonce(lock) is None
    lock._on_channel_message(
        {
            'type': 'message',
            'data': json.dumps({'response_channel': 'r', 'nonce': 'abc'}),
        }
    )

    assert [channel for channel, _ in published] == ['r', 'r']
    assert 'nonce' not in json.loads(published[0][1])
    assert json.loads(published[1][1])['nonce'] == 'abc'
    assert _seen_nonce(lock) == 'abc'

    # A nonce nobody is waiting for is echoed but never recorded.
    lock._on_channel_message(
        {
            'type': 'message',
            'data': json.dumps({'response_channel': 'r', 'nonce': 'other'}),
        }
    )
    assert _seen_nonce(lock) == 'abc'
    assert json.loads(published[2][1])['nonce'] == 'other'


def test_ping_nonce_is_recorded_by_the_subscription_callback() -> None:
    """The evidence is gathered where the frame arrives, not in the hook.

    The public `channel_handler` only answers. Calling it directly, as a
    subclass's replacement is free not to, records nothing, and without
    a check in flight the callback does not look at the frame at all.
    """
    lock, published = _recording_lock()
    ping: dict[str, str] = {
        'type': 'message',
        'data': json.dumps({'response_channel': 'r', 'nonce': 'abc'}),
    }

    # No check in flight: answered, nothing recorded.
    lock._on_channel_message(ping)
    assert _seen_nonce(lock) is None

    with lock._state_lock:
        lock._expected_ping_nonce = 'abc'
    # The public hook alone answers and records nothing.
    lock.channel_handler(ping)
    assert _seen_nonce(lock) is None
    # A frame that is no record is dropped by both halves.
    lock._on_channel_message({'type': 'message', 'data': '[' * 100_000})
    assert _seen_nonce(lock) is None

    lock._on_channel_message(ping)
    assert _seen_nonce(lock) == 'abc'
    assert [channel for channel, _ in published] == ['r', 'r', 'r']


@pytest.mark.parametrize(
    'frame',
    [b'\xff\xfe', b'1' * 4301, b'[' * 100_000, b'x' * 100_000],
    ids=['non-utf8', 'int-limit', 'deep-nesting', 'huge-garbage'],
)
def test_hostile_frame_does_not_revoke_held_lock(frame: bytes) -> None:
    """A held lock survives any frame another client publishes."""
    decoding, raw = _fake_server_pair()
    lost_calls: list[redis.RedisLock] = []
    channel: str = str(random.random())
    lock: redis.RedisLock = redis.RedisLock(
        channel,
        connection=decoding,
        thread_sleep_time=0.01,
        on_lost=lost_calls.append,
        interrupt_on_lost=False,
    )
    lock.acquire()
    try:
        worker: redis.PubSubWorkerThread | None = lock.thread
        assert worker is not None
        raw.publish(channel, frame)
        # Give the worker a few read cycles to either survive or die.
        time.sleep(0.1)
        assert worker.is_alive(), 'the worker died on a hostile frame'
        assert not lock.lost
        assert lost_calls == []
        lock.ensure_held()
        # Pings are still answered after the hostile frame.
        prober: redis.RedisLock = redis.RedisLock(channel, connection=decoding)
        assert [holder.holder_id for holder in prober.probe()] == [
            lock.holder_id
        ]
    finally:
        lock.release()


def test_parse_lock_response_treats_hostile_reply_as_legacy() -> None:
    """A reply that cannot be parsed safely is a legacy exclusive holder."""
    lock: redis.RedisLock = redis.RedisLock(str(random.random()))

    for data in ('[' * 100_000, '1' * 4301, 'x' * 100_000):
        holder: redis.RedisLockHolder = lock._parse_lock_response(data, 3)
        assert holder.legacy
        assert holder.mode is redis.RedisLockMode.EXCLUSIVE


# --- finding 6: copies ------------------------------------------------------


def test_copy_of_idle_lock_is_a_distinct_idle_holder(
    redis_connection: ConnectionFactory,
) -> None:
    """Copying an idle lock yields an independent lock with its own id."""
    connection: client.Redis = redis_connection()
    original: redis.RedisLock = redis.RedisLock(
        str(random.random()),
        connection=connection,
        flags=portalocker.LockFlags.SHARED,
        fencing=True,
    )

    twin: redis.RedisLock = copy.copy(original)

    assert twin is not original
    assert twin.holder_id != original.holder_id
    assert twin.channel == original.channel
    assert twin.flags == original.flags
    assert twin.fencing
    assert twin.connection is connection
    assert twin._state_lock is not original._state_lock
    assert twin._mode_lock is not original._mode_lock
    # Both can hold the (shared) channel at once, as two holders.
    original.acquire()
    try:
        twin.acquire()
        try:
            assert original._get_subscriber_count(connection) == 2
        finally:
            twin.release()
    finally:
        original.release()


def test_copy_of_held_lock_is_refused_and_original_stays_held(
    redis_connection: ConnectionFactory,
) -> None:
    """A copy of a held lock must not become a second subscription owner."""
    connection: client.Redis = redis_connection()
    lock: redis.RedisLock = redis.RedisLock(
        str(random.random()),
        connection=connection,
        interrupt_on_lost=False,
    )
    lock.acquire()
    try:
        with pytest.raises(TypeError):
            copy.copy(lock)
        with pytest.raises(TypeError):
            copy.deepcopy(lock)
        worker: redis.PubSubWorkerThread | None = lock.thread
        assert worker is not None and worker.is_alive()
        assert lock._get_subscriber_count(connection) == 1
        assert not lock.lost
        lock.ensure_held()
    finally:
        lock.release()


_PICKLE_PROTOCOLS: list[int] = list(range(pickle.HIGHEST_PROTOCOL + 1))


@pytest.mark.parametrize('protocol', _PICKLE_PROTOCOLS)
@pytest.mark.parametrize('held', [False, True], ids=['idle', 'held'])
def test_lock_cannot_be_pickled(protocol: int, held: bool) -> None:
    """The base class refuses pickle the way 4.4.2 did, held or idle.

    Nothing in `RedisLock` forbids it by name: the instance state holds
    thread locks (and, while held, the worker thread), which pickle
    cannot serialise on any protocol. The error is pickle's own, as it
    was in 4.4.2: ``TypeError``, except that Python 3.10 raises
    ``pickle.PicklingError`` for a thread lock on protocols 0 and 1.
    """
    decoding, _raw = _fake_server_pair()
    lock: redis.RedisLock = redis.RedisLock(
        str(random.random()),
        connection=decoding,
        interrupt_on_lost=False,
    )
    if held:
        lock.acquire()
    try:
        with pytest.raises(
            (TypeError, pickle.PicklingError),
            match=r"(?i)can(not|'t) pickle",
        ):
            pickle.dumps(lock, protocol)
        if held:
            assert not lock.lost
            lock.ensure_held()
    finally:
        lock.release()


class _ConfigOnlyRedisLock(redis.RedisLock):
    """Ships its configuration through pickle, as a 4.4.2 subclass could."""

    def __getstate__(self) -> dict[str, typing.Any]:
        return {'channel': self.channel, 'timeout': self.timeout}

    def __setstate__(self, state: dict[str, typing.Any]) -> None:
        redis.RedisLock.__init__(
            self,
            state['channel'],
            timeout=state['timeout'],
        )


@pytest.mark.parametrize('protocol', _PICKLE_PROTOCOLS)
def test_subclass_with_its_own_state_hooks_pickles(protocol: int) -> None:
    """A subclass that strips the process-local state pickles as on 4.4.2.

    The base class must not define a ``__reduce__`` of its own: pickle
    asks ``__reduce__`` first and would never reach the subclass's
    ``__getstate__``.
    """
    decoding, _raw = _fake_server_pair()
    channel: str = str(random.random())
    lock: _ConfigOnlyRedisLock = _ConfigOnlyRedisLock(
        channel,
        connection=decoding,
        timeout=0.25,
    )

    # The payload is this test's own lock, pickled one line earlier.
    payload: bytes = pickle.dumps(lock, protocol)
    twin: _ConfigOnlyRedisLock = pickle.loads(payload)  # noqa: S301

    assert type(twin) is _ConfigOnlyRedisLock
    assert twin.channel == channel
    assert twin.timeout == 0.25
    assert twin.pubsub is None
    # The twin is a working lock once it has a connection of its own.
    twin.connection = decoding
    twin.acquire()
    try:
        assert twin._get_subscriber_count(decoding) == 1
    finally:
        twin.release()


# --- finding 9: forged replies ---------------------------------------------


class _ScriptedPubSub:
    """A probe response pubsub that hands out prepared frames."""

    def __init__(self, frames: list[dict[str, typing.Any]]) -> None:
        self._frames: list[dict[str, typing.Any]] = list(frames)

    def subscribe(self, *_channels: str) -> None:
        self._frames.insert(0, {'type': 'subscribe'})

    def get_message(
        self,
        timeout: float = 0,
        ignore_subscribe_messages: bool = False,
    ) -> dict[str, typing.Any] | None:
        del timeout, ignore_subscribe_messages
        if self._frames:
            return self._frames.pop(0)
        return None

    def close(self) -> None:
        return None


def _record(
    holder_id: str, mode: str, elected: bool = False
) -> dict[str, typing.Any]:
    return {
        'type': 'message',
        'data': json.dumps(
            {
                'holder_id': holder_id,
                'mode': mode,
                'protocol': redis.REDIS_LOCK_PROTOCOL_VERSION,
                'elected': elected,
            }
        ),
    }


def _scripted_probe(
    lock: redis.RedisLock,
    monkeypatch: pytest.MonkeyPatch,
    frames: list[dict[str, typing.Any]],
    expected: int,
) -> list[redis.RedisLockHolder] | None:
    """Run ``_collect_lock_holders`` against prepared reply frames."""
    monkeypatch.setattr(
        lock, '_get_pubsub', lambda _c: _ScriptedPubSub(frames)
    )
    monkeypatch.setattr(lock, '_get_subscriber_count', lambda _c: expected)
    connection: typing.Any = lock.get_connection()
    monkeypatch.setattr(connection, 'publish', lambda *_a, **_k: 0)
    return lock._collect_lock_holders(connection, expected, 0.05, reap=False)


def test_probe_with_honest_replies_is_conclusive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    decoding, _raw = _fake_server_pair()
    lock: redis.RedisLock = redis.RedisLock('c', connection=decoding)
    frames = [_record(lock.holder_id, 'pending'), _record('b' * 32, 'shared')]
    holders = _scripted_probe(lock, monkeypatch, frames, 2)

    assert holders is not None
    assert {holder.holder_id for holder in holders} == {
        lock.holder_id,
        'b' * 32,
    }


def test_probe_with_surplus_distinct_ids_is_inconclusive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """More distinct ids than counted subscribers cannot be attributed."""
    decoding, _raw = _fake_server_pair()
    lock: redis.RedisLock = redis.RedisLock('c', connection=decoding)
    frames = [
        _record('a' * 32, 'shared'),
        _record('b' * 32, 'shared'),
        _record(lock.holder_id, 'pending'),
    ]

    assert _scripted_probe(lock, monkeypatch, frames, 2) is None


def test_probe_with_conflicting_duplicate_is_inconclusive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two different records for one id are a forgery or churn, not a vote."""
    decoding, _raw = _fake_server_pair()
    lock: redis.RedisLock = redis.RedisLock('c', connection=decoding)
    frames = [
        _record(lock.holder_id, 'pending'),
        _record('b' * 32, 'exclusive'),
        _record('b' * 32, 'shared'),
    ]

    assert _scripted_probe(lock, monkeypatch, frames, 2) is None


def test_probe_with_forged_own_record_is_inconclusive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reply claiming this lock's own id with another mode is forged."""
    decoding, _raw = _fake_server_pair()
    lock: redis.RedisLock = redis.RedisLock('c', connection=decoding)
    frames = [
        _record(lock.holder_id, 'shared'),
        _record('b' * 32, 'shared'),
    ]

    assert _scripted_probe(lock, monkeypatch, frames, 2) is None


def test_probe_with_identical_duplicate_stays_conclusive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retransmitted identical record is not a conflict."""
    decoding, _raw = _fake_server_pair()
    lock: redis.RedisLock = redis.RedisLock('c', connection=decoding)
    frames = [
        _record(lock.holder_id, 'pending'),
        _record('b' * 32, 'shared'),
        _record('b' * 32, 'shared'),
    ]

    assert _scripted_probe(lock, monkeypatch, frames, 2) is not None


# --- finding 8: silent foreign subscriber ----------------------------------


def test_silent_foreign_subscriber_is_reported_once_per_acquire(
    redis_connection: ConnectionFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A short probe the reaper cannot explain logs one warning."""
    channel: str = str(random.random())
    foreign: client.PubSub = _shared._pubsub_of(redis_connection())
    foreign.subscribe(channel)
    assert _wait_for(
        lambda: foreign.get_message(timeout=0.01) is not None,
        timeout=2.0,
    )
    lock: redis.RedisLock = redis.RedisLock(
        channel,
        connection=redis_connection(),
        thread_sleep_time=0.01,
        unavailable_timeout=0.05,
        check_interval=0.01,
    )
    try:
        with (
            caplog.at_level(logging.WARNING, logger='portalocker.redis'),
            pytest.raises(portalocker.AlreadyLocked),
        ):
            lock.acquire(timeout=0.3)
    finally:
        foreign.close()
    warnings_ = [
        record
        for record in caplog.records
        if 'unidentified subscriber' in record.getMessage()
    ]
    assert len(warnings_) == 1
    assert channel in warnings_[0].getMessage()


def test_foreign_subscriber_warning_is_not_repeated_within_an_acquire(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A second short probe in the same acquire logs nothing more.

    The test above needs two probes inside its timeout to reach the
    second call, which a slow runner does not always manage. This one
    makes both calls itself.
    """
    lock: redis.RedisLock = redis.RedisLock(
        str(random.random()),
        connection=fakeredis.FakeRedis(),
    )
    with caplog.at_level(logging.WARNING, logger='portalocker.redis'):
        lock._warn_foreign_subscribers(1)
        lock._warn_foreign_subscribers(2)
    warnings_: list[logging.LogRecord] = [
        record
        for record in caplog.records
        if 'unidentified subscriber' in record.getMessage()
    ]
    assert len(warnings_) == 1
    assert ' 1 unidentified' in warnings_[0].getMessage()


# --- self-checks a test expects to pass -------------------------------------

#: Seconds a self-check that a test expects to pass may take. A check
#: has ``min(self_check_interval, unavailable_timeout)`` seconds for
#: its echo, so a lock is given this for both. A check that passes
#: returns when its echo arrives, and `_passes_a_self_check` starts it
#: without waiting for the interval, so nothing waits this long while
#: the tests pass.
_CHECK_BUDGET: float = 5.0


def _passes_a_self_check(lock: redis.RedisLock) -> bool:
    """Have ``lock`` run a self-check now and report whether it passed.

    The first check of a hold is due one interval into it, and a check
    never has longer than the interval for its echo. A test that waits
    for a check to come due can therefore only give it a short budget,
    and a slow machine uses a short budget up: the check of a healthy
    lock fails and the lock is lost. The locks of these tests have a
    long interval instead, and the gate of the next check is opened
    here by hand. The worker thread arms the gate again after a check
    that passed and after no other, and a check that failed loses the
    lock.
    """
    with lock._state_lock:
        lock._next_self_check = 0.0
    _wait_for(
        lambda: lock._next_self_check > 0.0 or lock.lost,
        _CHECK_BUDGET * 2,
    )
    return lock._next_self_check > 0.0 and not _lost(lock)


# --- finding 10: self-check nonce ------------------------------------------


def test_self_check_rejects_forged_echo(
    redis_connection: ConnectionFactory,
) -> None:
    """A forged reply carrying the public holder_id must not pass the check.

    The holder's own handler is silenced, and a forger that watches
    every response channel answers each ping with this holder's public
    id. Only an echo the held subscription itself delivered counts, so
    the check must still fail and the lock must be lost.
    """
    channel: str = str(random.random())
    lost_calls: list[redis.RedisLock] = []
    lock: redis.RedisLock = redis.RedisLock(
        channel,
        connection=redis_connection(),
        thread_sleep_time=0.01,
        # A short budget on purpose: the test waits for a check to
        # fail, and a check that fails waits its whole budget out. A
        # slow machine cannot turn the test red through it, because a
        # check that runs out of time loses the lock as well.
        unavailable_timeout=0.5,
        self_check_interval=0.1,
        on_lost=lost_calls.append,
        interrupt_on_lost=False,
    )
    forger_connection: client.Redis = redis_connection()
    forger: client.PubSub = _shared._pubsub_of(forger_connection)
    forger.psubscribe(f'{channel}')
    stop = threading.Event()

    def forge() -> None:
        while not stop.is_set():
            message: typing.Any = forger.get_message(timeout=0.01)
            if not message or message.get('type') != 'pmessage':
                continue
            try:
                ping: typing.Any = json.loads(message['data'])
                response_channel: typing.Any = ping.get('response_channel')
            except (ValueError, AttributeError):
                continue
            if isinstance(response_channel, str):
                forger_connection.publish(
                    response_channel,
                    json.dumps(
                        {
                            'holder_id': lock.holder_id,
                            'mode': 'exclusive',
                            'protocol': redis.REDIS_LOCK_PROTOCOL_VERSION,
                            'elected': True,
                            'nonce': ping.get('nonce'),
                        }
                    ),
                )

    thread = threading.Thread(target=forge, daemon=True)
    thread.start()
    lock.acquire()
    try:
        worker: redis.PubSubWorkerThread | None = lock.thread
        assert worker is not None
        _disable_ping_handler(lock)
        assert _wait_for(lambda: not worker.is_alive(), timeout=5.0), (
            'the forged echo passed the self-check'
        )
        assert lock.lost
        assert lost_calls == [lock]
    finally:
        stop.set()
        thread.join(timeout=2)
        forger.close()
        lock.release()


# --- finding 4: fence token liveness ---------------------------------------


def test_fenced_grant_is_abandoned_when_subscription_dies_at_incr(
    redis_connection: ConnectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A token drawn by a holder whose subscription is dead is never used.

    The subscription's handler is silenced the moment the first INCR
    runs, so that grant can no longer prove its subscription is live.
    The attempt must be abandoned (token 1 burned) and the retry's grant
    carries the next token.
    """
    connection: client.Redis = redis_connection()
    lock: redis.RedisLock = redis.RedisLock(
        str(random.random()),
        connection=connection,
        thread_sleep_time=0.01,
        unavailable_timeout=0.3,
        check_interval=0.01,
        fencing=True,
        interrupt_on_lost=False,
    )
    original_incr: typing.Callable[..., typing.Any] = connection.incr
    incr_calls: list[int] = []

    def incr_then_silence(name: str, amount: int = 1) -> typing.Any:
        token: typing.Any = original_incr(name, amount)
        incr_calls.append(int(token))
        if len(incr_calls) == 1:
            _disable_ping_handler(lock)
        return token

    monkeypatch.setattr(connection, 'incr', incr_then_silence)

    lock.acquire(timeout=5)
    try:
        assert incr_calls[0] == 1
        assert lock.fence_token == incr_calls[-1]
        token: int | None = lock.fence_token
        assert token is not None
        assert token >= 2
    finally:
        lock.release()


# --- finding 17: forked child identity --------------------------------------


@pytest.mark.skipif(os.name == 'nt', reason='os.fork is POSIX-only')
def test_forked_child_gets_its_own_holder_id() -> None:
    """A forked child is a distinct holder on the wire."""
    decoding, _raw = _fake_server_pair()
    lock: redis.RedisLock = redis.RedisLock(
        str(random.random()),
        connection=decoding,
        interrupt_on_lost=False,
    )
    parent_id: str = lock.holder_id
    read_fd, write_fd = os.pipe()
    pid: int = os.fork()
    if pid == 0:  # pragma: no cover - child process, exits via os._exit
        os.close(read_fd)
        os.write(write_fd, lock.holder_id.encode())
        os._exit(0)
    os.close(write_fd)
    child_id: str = os.read(read_fd, 64).decode()
    os.close(read_fd)
    _waited, status = os.waitpid(pid, 0)

    assert os.waitstatus_to_exitcode(status) == 0
    assert len(child_id) == 32
    assert child_id != parent_id
    assert lock.holder_id == parent_id


def test_copy_of_lock_with_own_connection_does_not_share_it() -> None:
    """A twin never closes a connection the original created."""
    original: redis.RedisLock = redis.RedisLock(str(random.random()))

    twin: redis.RedisLock = copy.copy(original)

    assert original.close_connection
    assert twin.connection is None


def test_after_fork_hook_reallocates_holder_id() -> None:
    """The fork hook gives every live lock a fresh holder identity."""
    lock: redis.RedisLock = redis.RedisLock(str(random.random()))
    before: str = lock.holder_id

    utils._reinit_state_locks_after_fork()

    assert lock.holder_id != before
    assert len(lock.holder_id) == 32


def test_fenced_grant_confirm_abandons_when_the_lock_leaves_acquiring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A release racing the fence confirm abandons the attempt quietly."""
    decoding, _raw = _fake_server_pair()
    lock: redis.RedisLock = redis.RedisLock(
        str(random.random()),
        connection=decoding,
        fencing=True,
    )

    def abandoned(*_args: typing.Any, **_kwargs: typing.Any) -> bool:
        raise redis._SelfCheckAbandoned

    monkeypatch.setattr(lock, '_await_own_echo', abandoned)

    assert lock._confirm_fenced_grant(decoding) is False


# --- the fencing token of a lock whose fenced acquire raised ---------------


def _fenced_lock(channel: str, connection: client.Redis) -> redis.RedisLock:
    """Return a fenced lock whose confirm a slow run keeps.

    The confirm of a grant has ``unavailable_timeout`` seconds for its
    echo. A confirm that passes returns when the echo arrives, and one
    a test makes raise does so at its first step, so nothing waits this
    long while the tests pass.
    """
    return redis.RedisLock(
        channel,
        connection=connection,
        thread_sleep_time=0.01,
        unavailable_timeout=_CHECK_BUDGET,
        fencing=True,
        interrupt_on_lost=False,
    )


def _raise_on_the_reply_pool(
    reply_pool: typing.Any,
    original: typing.Callable[..., typing.Any],
    error: BaseException,
) -> typing.Callable[..., typing.Any]:
    """Return ``original`` with ``error`` raised for a reply subscription.

    The first argument of ``original`` is a pubsub. One on the reply
    pool belongs to a reply wait, and every other one is served.
    """

    def refuse(
        pubsub: client.PubSub,
        *args: typing.Any,
        **kwargs: typing.Any,
    ) -> typing.Any:
        if pubsub.connection_pool is reply_pool:
            raise error
        return original(pubsub, *args, **kwargs)

    return refuse


def _raise_out_of_the_confirm(
    patch: pytest.MonkeyPatch,
    lock: redis.RedisLock,
    place: str,
    error: BaseException,
) -> None:
    """Make the confirm of a fenced grant of ``lock`` raise ``error``.

    The confirm runs between the draw of the token and the grant. It
    subscribes to a reply channel on the reply pool, reads on that
    subscription and publishes its ping on the client of the caller,
    and ``place`` names the one of the three that raises.
    """
    connection: client.Redis = lock.get_connection()
    reply_pool: typing.Any = _reply_pool(lock, connection)
    if place == 'subscribe':
        patch.setattr(
            client.PubSub,
            'subscribe',
            _raise_on_the_reply_pool(
                reply_pool,
                client.PubSub.subscribe,
                error,
            ),
        )
    elif place == 'read':
        patch.setattr(
            redis,
            '_read_frame',
            _raise_on_the_reply_pool(reply_pool, redis._read_frame, error),
        )
    else:

        def publish(*_args: typing.Any, **_kwargs: typing.Any) -> typing.Any:
            raise error

        patch.setattr(connection, 'publish', publish)


@pytest.mark.parametrize(
    ('place', 'error', 'raised'),
    [
        pytest.param(
            'subscribe',
            redis_exceptions.MaxConnectionsError('Too many connections'),
            redis_exceptions.MaxConnectionsError,
            id='subscribe-MaxConnectionsError',
        ),
        pytest.param(
            'subscribe',
            redis_exceptions.AuthenticationError('invalid password'),
            redis_exceptions.AuthenticationError,
            id='subscribe-AuthenticationError',
        ),
        pytest.param(
            'read',
            redis_exceptions.NoPermissionError('no access to the channel'),
            redis_exceptions.NoPermissionError,
            id='read-NoPermissionError',
        ),
        pytest.param(
            'publish',
            RuntimeError('the publish broke'),
            RuntimeError,
            id='publish-RuntimeError',
        ),
        pytest.param(
            'read',
            KeyboardInterrupt(),
            KeyboardInterrupt,
            id='read-KeyboardInterrupt',
        ),
        pytest.param(
            'subscribe',
            SystemExit(1),
            SystemExit,
            id='subscribe-SystemExit',
        ),
        pytest.param(
            'subscribe',
            redis_exceptions.ConnectionError('the connection dropped'),
            exceptions.AlreadyLocked,
            id='subscribe-ConnectionError',
        ),
    ],
)
def test_fenced_acquire_that_raises_out_of_its_confirm_leaves_no_token(
    redis_connection: ConnectionFactory,
    monkeypatch: pytest.MonkeyPatch,
    place: str,
    error: BaseException,
    raised: type[BaseException],
) -> None:
    """`fence_token` is `None` after a fenced grant's confirm raised.

    The token is drawn before the confirm of the grant, and the confirm
    waits for a reply, which 4.4.2 did not. An error that leaves
    ``acquire`` from inside that wait leaves a lock that holds nothing,
    so the token it drew is the token of no grant. The cases are the
    kinds of error that can leave the confirm: a connection error the
    lock does not retry (the first two), any other exception of
    redis-py or of the caller's own classes, and an interrupt. The last
    case is a connection error the lock does retry: the attempt is
    abandoned and ``acquire(timeout=0)`` raises `AlreadyLocked`.

    Nothing else about the failed acquire differs from one that failed
    before the draw: it raises the error as it is, the lock is inactive
    and off the channel, another lock takes the channel, and the same
    lock acquires afterwards with the next token. The token of the
    failed attempt is a gap in the counter.
    """
    channel: str = str(random.random())
    connection: client.Redis = redis_connection()
    lock: redis.RedisLock = _fenced_lock(channel, connection)
    with monkeypatch.context() as patch:
        _raise_out_of_the_confirm(patch, lock, place, error)
        with pytest.raises(raised) as caught:
            lock.acquire(timeout=0)

    assert (caught.value is error) == (raised is type(error))
    assert lock.pubsub is None
    assert lock.thread is None
    assert not _lost(lock)
    assert connection.pubsub_numsub(channel)[0][1] == 0
    other: redis.RedisLock = redis.RedisLock(
        channel,
        connection=redis_connection(),
        thread_sleep_time=0.01,
    )
    other.acquire(timeout=0)
    other.release()
    assert lock.fence_token is None

    lock.acquire(timeout=0)
    try:
        assert lock.fence_token == 2
    finally:
        lock.release()


def test_fenced_acquire_whose_rollback_is_interrupted_leaves_no_token(
    redis_connection: ConnectionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The token is gone before the rollback of the failed acquire runs.

    The rollback is a ``release``, and an interrupt can arrive in it as
    in any other call. The caller then gets the interrupt out of
    ``acquire`` and still reads no token of a grant that did not
    happen.
    """
    lock: redis.RedisLock = _fenced_lock(
        str(random.random()),
        redis_connection(),
    )

    def interrupted() -> None:
        raise KeyboardInterrupt

    try:
        with monkeypatch.context() as patch:
            _raise_out_of_the_confirm(
                patch,
                lock,
                'publish',
                RuntimeError('the publish broke'),
            )
            patch.setattr(lock, 'release', interrupted)
            with pytest.raises(KeyboardInterrupt):
                lock.acquire(timeout=0)

        assert lock.fence_token is None
    finally:
        lock.release()


class _RaiseAtTheDraw(logging.Filter):
    """Raise ``error`` at the debug record of the draw of a token."""

    def __init__(self, error: BaseException) -> None:
        super().__init__()
        self.error: BaseException = error

    def filter(self, record: logging.LogRecord) -> bool:
        if (
            record.levelno == logging.DEBUG
            and 'drew fence token' in record.getMessage()
        ):
            raise self.error
        return True


def test_fenced_acquire_that_raises_at_the_record_of_the_draw_keeps_its_token(
    redis_connection: ConnectionFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An error that leaves ``acquire`` before the confirm keeps the token.

    The draw logs a debug record once the token is stored, before the
    confirm of the grant starts, and 4.4.2 logs the same record at the
    same place. A filter on the logger that raises at that record makes
    the error leave ``acquire`` without a confirm. The lock is inactive
    and the channel is free, and `fence_token` reads the token that was
    drawn.

    This is the behaviour of 4.4.2, kept on purpose: the confirm is the
    one step between the draw and the grant that 4.4.2 does not have,
    and the clear for an error out of it is the only clear that was
    added. It is no promise that the token of such an ``acquire`` means
    anything, because no grant carried it.
    """
    channel: str = str(random.random())
    connection: client.Redis = redis_connection()
    lock: redis.RedisLock = _fenced_lock(channel, connection)
    error: RuntimeError = RuntimeError('the logging broke')
    at_the_draw: _RaiseAtTheDraw = _RaiseAtTheDraw(error)
    logger: logging.Logger = logging.getLogger('portalocker.redis')
    logger.addFilter(at_the_draw)
    try:
        with (
            caplog.at_level(logging.DEBUG, logger='portalocker.redis'),
            pytest.raises(RuntimeError) as caught,
        ):
            lock.acquire(timeout=0)
    finally:
        logger.removeFilter(at_the_draw)

    assert caught.value is error
    assert lock.pubsub is None
    assert lock.thread is None
    assert not _lost(lock)
    assert connection.pubsub_numsub(channel)[0][1] == 0
    other: redis.RedisLock = redis.RedisLock(
        channel,
        connection=redis_connection(),
        thread_sleep_time=0.01,
    )
    other.acquire(timeout=0)
    other.release()
    assert lock.fence_token == 1

    lock.acquire(timeout=0)
    try:
        assert lock.fence_token == 2
    finally:
        lock.release()


def test_acquire_refused_on_an_active_lock_keeps_the_token_of_its_hold(
    redis_connection: ConnectionFactory,
) -> None:
    """An ``acquire`` a held lock refuses starts no acquisition.

    It raises before anything of the hold is touched, so the lock is
    still held and still reads the token of that hold, which is the
    token of a grant that did happen.
    """
    lock: redis.RedisLock = _fenced_lock(
        str(random.random()),
        redis_connection(),
    )
    lock.acquire(timeout=0)
    try:
        with pytest.raises(exceptions.LockException, match='already active'):
            lock.acquire(timeout=0)
        assert lock.fence_token == 1
        lock.ensure_held()
    finally:
        lock.release()


# --- review follow-ups: nonce clobbering, drain cap, response decoding -----


def _forger(
    connection_factory: ConnectionFactory,
    channel: str,
    reply: typing.Callable[[dict[str, typing.Any]], bytes | str | None],
) -> tuple[threading.Thread, threading.Event]:
    """Start a thread that answers every ping on ``channel`` with ``reply``.

    ``reply`` receives the decoded ping and returns the payload to
    publish on its response channel, or ``None`` to publish nothing.
    The thread owns its subscription and closes it when ``stop`` is set.
    """
    forger_connection: client.Redis = connection_factory()
    raw_connection: typing.Any = connection_factory()
    forger: client.PubSub = _shared._pubsub_of(forger_connection)
    forger.subscribe(channel)
    stop = threading.Event()

    def run() -> None:
        try:
            while not stop.is_set():
                message: typing.Any = forger.get_message(timeout=0.01)
                if not message or message.get('type') != 'message':
                    continue
                ping: dict[str, typing.Any] | None = redis._decode_frame(
                    message.get('data'),
                )
                if ping is None:
                    continue
                response_channel: typing.Any = ping.get('response_channel')
                payload: bytes | str | None = reply(ping)
                if isinstance(response_channel, str) and payload is not None:
                    raw_connection.publish(response_channel, payload)
        finally:
            forger.close()
            forger_connection.close()
            raw_connection.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, stop


def test_self_check_survives_a_flood_of_foreign_nonces(
    redis_connection: ConnectionFactory,
) -> None:
    """Pings with other nonces must not erase the check's own evidence.

    Five checks run one after the other while the flood goes on, each
    started by the test, so that the flood and not the clock decides
    how many pings with another nonce a check sees.
    """
    channel: str = str(random.random())
    lock: redis.RedisLock = redis.RedisLock(
        channel,
        connection=redis_connection(),
        thread_sleep_time=0.01,
        unavailable_timeout=_CHECK_BUDGET,
        self_check_interval=_CHECK_BUDGET,
        interrupt_on_lost=False,
    )
    noise: client.Redis = redis_connection()
    stop = threading.Event()
    sent: list[int] = []

    def flood() -> None:
        while not stop.is_set():
            noise.publish(
                channel,
                json.dumps(
                    {
                        'message': 'ping',
                        'response_channel': f'{channel}-noise',
                        'nonce': os.urandom(16).hex(),
                    }
                ),
            )
            sent.append(1)
            time.sleep(0.005)

    thread = threading.Thread(target=flood, daemon=True)
    lock.acquire()
    try:
        thread.start()
        assert _wait_for(lambda: len(sent) > 20), 'the flood never ran'
        assert [_passes_a_self_check(lock) for _ in range(5)] == [True] * 5
        assert not lock.lost
        lock.ensure_held()
        worker: redis.PubSubWorkerThread | None = lock.thread
        assert worker is not None and worker.is_alive()
    finally:
        stop.set()
        thread.join(timeout=2)
        lock.release()


def test_probe_flood_past_the_drain_cap_is_inconclusive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A flood of duplicates cannot hide a forged surplus behind the cap."""
    decoding, _raw = _fake_server_pair()
    lock: redis.RedisLock = redis.RedisLock('c', connection=decoding)
    frames = [_record(lock.holder_id, 'pending'), _record('b' * 32, 'shared')]
    frames += [_record('b' * 32, 'shared')] * (redis._SURPLUS_DRAIN_FRAMES + 5)
    frames.append(_record('c' * 32, 'shared'))

    assert _scripted_probe(lock, monkeypatch, frames, 2) is None


def test_probe_survives_undecodable_frames_on_its_response_channel(
    redis_connection: ConnectionFactory,
) -> None:
    """Garbage bytes on a response channel do not abort the acquire."""
    channel: str = str(random.random())
    holder: redis.RedisLock = redis.RedisLock(
        channel,
        connection=redis_connection(),
        thread_sleep_time=0.01,
        interrupt_on_lost=False,
    )
    holder.acquire()
    thread, stop = _forger(
        redis_connection, channel, lambda _ping: b'\xff\xfe\xfd'
    )
    contender: redis.RedisLock = redis.RedisLock(
        channel,
        connection=redis_connection(),
        thread_sleep_time=0.01,
        unavailable_timeout=0.3,
    )
    try:
        with pytest.raises(portalocker.AlreadyLocked):
            contender.acquire(timeout=0.5, fail_when_locked=True)
        assert not holder.lost
    finally:
        stop.set()
        thread.join(timeout=5)
        contender.release()
        holder.release()


def test_self_check_survives_undecodable_frames_on_its_response_channel(
    redis_connection: ConnectionFactory,
) -> None:
    """Garbage bytes on the self-check's response channel are not a loss."""
    channel: str = str(random.random())
    lock: redis.RedisLock = redis.RedisLock(
        channel,
        connection=redis_connection(),
        thread_sleep_time=0.01,
        unavailable_timeout=_CHECK_BUDGET,
        self_check_interval=_CHECK_BUDGET,
        interrupt_on_lost=False,
    )
    lock.acquire()
    # `_forger` sends its subscribe command before it returns, so the
    # forger answers the pings of the checks below.
    thread, stop = _forger(
        redis_connection, channel, lambda _ping: b'\xff\xfe\xfd'
    )
    try:
        assert [_passes_a_self_check(lock) for _ in range(3)] == [True] * 3
        assert not lock.lost
        lock.ensure_held()
    finally:
        stop.set()
        thread.join(timeout=5)
        lock.release()


def test_strict_factory_client_loses_the_lock_loudly_on_a_non_utf8_frame() -> (
    None
):
    """A strictly decoding factory client is a loss, reported at once.

    redis-py's pure-python parser stays in error after one undecodable
    frame on a strict connection, so a reader that swallowed the error
    would go deaf while still reporting the lock held. The documented
    contract stands: a factory client must decode with replacement, and
    one that does not loses the lock the moment the frame arrives.
    """
    server: fakeredis.FakeServer = fakeredis.FakeServer()
    channel: str = str(random.random())
    lost_calls: list[redis.RedisLock] = []
    lock: redis.RedisLock = redis.RedisLock(
        channel,
        connection=fakeredis.FakeStrictRedis(
            server=server, decode_responses=True
        ),
        thread_sleep_time=0.01,
        interrupt_on_lost=False,
        on_lost=lost_calls.append,
        subscription_connection_factory=lambda: fakeredis.FakeStrictRedis(
            server=server, decode_responses=True
        ),
    )
    raw: client.Redis = fakeredis.FakeStrictRedis(server=server)
    lock.acquire()
    try:
        worker: redis.PubSubWorkerThread | None = lock.thread
        assert worker is not None
        raw.publish(channel, b'\xff\xfe')
        assert _wait_for(lambda: not worker.is_alive(), timeout=5.0)
        assert lock.lost
        assert lost_calls == [lock]
    finally:
        lock.release()


def test_response_client_decodes_with_replacement(
    redis_connection: ConnectionFactory,
) -> None:
    """Probe and self-check replies are read through a tolerant client."""
    connection: client.Redis = redis_connection()
    lock: redis.RedisLock = redis.RedisLock(
        str(random.random()),
        connection=connection,
    )

    response_client: client.Redis = lock._get_response_client(connection)

    assert response_client is not connection
    kwargs: typing.Any = response_client.get_connection_kwargs()
    assert kwargs.get('encoding_errors') == 'replace'
    assert kwargs.get('decode_responses') is True
    assert lock._get_response_client(connection) is response_client
    lock.release()
    assert redis._registered_response_client(lock) is None


def test_response_client_falls_back_to_the_command_connection() -> None:
    """A pool the derivation cannot clone keeps the released behaviour."""
    lock: redis.RedisLock = redis.RedisLock(str(random.random()))

    class Exotic:
        connection_pool: typing.Any = object()

        def get_connection_kwargs(self) -> dict[str, typing.Any]:
            raise AttributeError('no kwargs')

    exotic: typing.Any = Exotic()
    assert lock._get_response_client(exotic) is exotic
    lock.release()


class _RestoreCounting:
    """Mixin that counts how often its state was restored."""

    restored: int = 0

    def __setstate__(self, state: dict[str, typing.Any]) -> None:
        vars(self).update(state)
        type(self).restored += 1


class _CountingRedisLock(_RestoreCounting, redis.RedisLock):
    pass


def test_copy_honours_a_subclass_setstate() -> None:
    """An idle copy goes through the subclass's own __setstate__."""
    _CountingRedisLock.restored = 0
    lock: _CountingRedisLock = _CountingRedisLock(str(random.random()))

    twin: redis.RedisLock = copy.copy(lock)

    assert isinstance(twin, _CountingRedisLock)
    assert _CountingRedisLock.restored == 1
    assert twin.holder_id != lock.holder_id


def test_held_subscription_service_is_capped_per_poll() -> None:
    """A held subscription that never empties is serviced a bounded amount.

    Without the cap a flood on the lock channel would keep the check
    reading the held side forever and never poll its response channel.
    """
    lock: redis.RedisLock = redis.RedisLock(str(random.random()))
    with lock._state_lock:
        lock._lock_state = redis._LockState.HELD
    response: _ScriptedPubSub = _ScriptedPubSub([])
    reads: list[int] = []

    class EndlessHeld:
        def get_message(
            self,
            timeout: float = 0.0,
            ignore_subscribe_messages: bool = False,
        ) -> dict[str, typing.Any]:
            reads.append(1)
            return {'type': 'message', 'data': 'noise'}

    deadline: float = time.monotonic() + 0.05
    replied: bool = lock._await_self_check_frame(
        typing.cast('client.PubSub', response),
        typing.cast('client.PubSub', EndlessHeld()),
        deadline,
        0.001,
        lambda _frame: False,
    )
    with lock._state_lock:
        lock._lock_state = redis._LockState.IDLE

    assert replied is False
    assert len(reads) % redis._HELD_SERVICE_FRAMES == 0
    assert len(reads) >= redis._HELD_SERVICE_FRAMES


def test_response_client_race_keeps_the_first_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two threads deriving at once keep one client and close the other."""
    decoding, _raw = _fake_server_pair()
    lock: redis.RedisLock = redis.RedisLock(str(random.random()))
    first: redis.RedisLock | None = None
    pool_type: type = type(decoding.connection_pool)
    original_init: typing.Callable[..., None] = getattr(  # noqa: B009
        pool_type, '__init__'
    )

    def racing_init(
        self: typing.Any, *args: typing.Any, **kwargs: typing.Any
    ) -> None:
        original_init(self, *args, **kwargs)
        # Simulate the other thread winning while this clone was built.
        if redis._registered_response_client(lock) is None:
            redis._register_response_client(
                lock, typing.cast('client.Redis', first)
            )

    winner: client.Redis = fakeredis.FakeStrictRedis(
        server=fakeredis.FakeServer(), decode_responses=True
    )
    first = typing.cast('redis.RedisLock', winner)
    monkeypatch.setattr(pool_type, '__init__', racing_init)

    assert lock._get_response_client(decoding) is winner
    lock.release()


def test_release_reports_a_response_client_close_error() -> None:
    """A response client that fails to close reports that error.

    The pool of the client is left alone: its only connections are
    those of reply subscriptions, which disconnect their own, and one
    still in use belongs to a probe in flight on another thread.
    """
    decoding, _raw = _fake_server_pair()
    lock: redis.RedisLock = redis.RedisLock(
        str(random.random()),
        connection=decoding,
    )
    response_client: client.Redis = lock._get_response_client(decoding)
    disconnects: list[tuple[typing.Any, ...]] = []

    def failing_close() -> None:
        raise RuntimeError('close failed')

    def recording_disconnect(*args: typing.Any, **_kwargs: typing.Any) -> None:
        disconnects.append(args)

    setattr(response_client, 'close', failing_close)  # noqa: B010
    setattr(  # noqa: B010
        response_client.connection_pool, 'disconnect', recording_disconnect
    )

    with pytest.raises(RuntimeError, match='close failed'):
        lock.release()
    assert redis._registered_response_client(lock) is None
    assert disconnects == []


class _SlottedRedisLock(redis.RedisLock):
    __slots__ = ('extra',)
    extra: str


def test_copy_keeps_a_subclass_slot_value() -> None:
    """An idle copy carries slot values, as the released copy did."""
    lock: _SlottedRedisLock = _SlottedRedisLock(str(random.random()))
    lock.extra = 'spam'

    twin: redis.RedisLock = copy.copy(lock)

    assert isinstance(twin, _SlottedRedisLock)
    assert twin.extra == 'spam'
    assert twin.holder_id != lock.holder_id


class _PrivateSlotRedisLock(redis.RedisLock):
    __slots__ = ('__secret',)

    def __init__(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        super().__init__(*args, **kwargs)
        self.__secret = 'eggs'

    @property
    def secret(self) -> str:
        return self.__secret


def test_copy_keeps_a_mangled_private_slot() -> None:
    """A private slot name is read under its mangled name."""
    lock: _PrivateSlotRedisLock = _PrivateSlotRedisLock(str(random.random()))

    twin: redis.RedisLock = copy.copy(lock)

    assert isinstance(twin, _PrivateSlotRedisLock)
    assert twin.secret == 'eggs'


def test_slot_names_follow_copyreg() -> None:
    """Pseudo slots are skipped, a string form and bare classes are read."""

    class Base:
        __slots__ = ('__dict__', '__weakref__', 'plain')

    class _(Base):  # noqa: N801 - an all-underscore name is never mangled
        __slots__ = '__bare'

    assert redis._slot_names(_) == ['__bare', 'plain']


@pytest.mark.parametrize(
    ('payload', 'expected'),
    [
        (b'{"message": "ping"}', {'message': 'ping'}),
        (bytearray(b'{"message": "ping"}'), {'message': 'ping'}),
        (b'\xff\xfe', None),
        (b'{' * 5000, None),
        (b'[1]', None),
        (None, None),
        (42, None),
    ],
    ids=[
        'bytes',
        'bytearray',
        'not-utf8',
        'oversized',
        'not-an-object',
        'none',
        'integer',
    ],
)
def test_decode_frame_accepts_bytes_as_the_release_did(
    payload: typing.Any, expected: dict[str, typing.Any] | None
) -> None:
    """A byte payload is a record when it decodes, as json.loads allowed."""
    assert redis._decode_frame(payload) == expected


def _bytes_client(factory: ConnectionFactory) -> client.Redis:
    """A client on the same server that returns bytes, redis-py's default."""
    pool: ConnectionPool = factory().connection_pool
    pool_type: typing.Any = type(pool)
    raw_pool: ConnectionPool = pool_type(
        connection_class=pool.connection_class,
        **{**pool.connection_kwargs, 'decode_responses': False},
    )
    return client.Redis(connection_pool=raw_pool)


def test_holder_on_a_bytes_factory_client_answers_pings(
    redis_connection: ConnectionFactory,
) -> None:
    """A factory client with ``decode_responses=False`` keeps working."""
    channel: str = str(random.random())
    bytes_client: client.Redis = _bytes_client(redis_connection)
    holder: redis.RedisLock = redis.RedisLock(
        channel,
        connection=redis_connection(),
        thread_sleep_time=0.01,
        subscription_connection_factory=lambda: bytes_client,
        self_check_interval=0.2,
        interrupt_on_lost=False,
    )
    prober: redis.RedisLock = redis.RedisLock(
        channel,
        connection=redis_connection(),
        timeout=1,
        unavailable_timeout=0.5,
    )
    holder.acquire()
    try:
        holders: list[redis.RedisLockHolder] = prober.probe(timeout=1)
        assert [h.holder_id for h in holders] == [holder.holder_id]
        time.sleep(0.7)
        assert not holder.lost
        holder.ensure_held()
        with pytest.raises(exceptions.AlreadyLocked):
            prober.acquire(timeout=0.3, fail_when_locked=True)
    finally:
        holder.release()
        prober.release()


class _PickyPool(ConnectionPool):
    """A pool whose constructor the response-client derivation cannot call."""

    def __init__(self, token: str, **kwargs: typing.Any) -> None:
        self.token: str = token
        super().__init__(**kwargs)


def test_bytes_command_connection_behind_an_unclonable_pool_keeps_the_lock(
    redis_connection: ConnectionFactory,
) -> None:
    """The fallback reads byte replies on the command connection itself."""
    channel: str = str(random.random())
    pool: ConnectionPool = _bytes_client(redis_connection).connection_pool
    picky: client.Redis = client.Redis(
        connection_pool=_PickyPool(
            'spam',
            connection_class=pool.connection_class,
            **pool.connection_kwargs,
        ),
    )
    holder: redis.RedisLock = redis.RedisLock(
        channel,
        connection=picky,
        thread_sleep_time=0.01,
        subscription_connection_factory=lambda: redis_connection(),
        self_check_interval=0.2,
        interrupt_on_lost=False,
    )
    other: redis.RedisLock = redis.RedisLock(
        channel,
        connection=redis_connection(),
        timeout=1,
        unavailable_timeout=0.5,
    )
    other_holder: redis.RedisLock = redis.RedisLock(
        channel,
        connection=redis_connection(),
    )
    other_holder.acquire()
    try:
        assert holder._get_response_client(picky) is picky
        holders: list[redis.RedisLockHolder] = holder.probe(timeout=1)
        assert [h.holder_id for h in holders] == [other_holder.holder_id]
    finally:
        other_holder.release()
    holder.acquire()
    try:
        time.sleep(0.7)
        assert not holder.lost
        holder.ensure_held()
        assert [h.holder_id for h in other.probe(timeout=1)] == [
            holder.holder_id
        ]
    finally:
        holder.release()


class _OwnShapeRedisLock(redis.RedisLock):
    """A subclass that owns its state shape through both hooks."""

    def __getstate__(self) -> dict[str, typing.Any]:
        return {'shape': 'custom', 'rest': dict(vars(self))}

    def __setstate__(self, state: dict[str, typing.Any]) -> None:
        assert state['shape'] == 'custom'
        vars(self).update(state['rest'])
        self.restored_from = state['shape']


def test_copy_goes_through_a_subclass_getstate() -> None:
    """A subclass with its own hook pair sees its own shape on copy."""
    lock: _OwnShapeRedisLock = _OwnShapeRedisLock(str(random.random()))

    twin: redis.RedisLock = copy.copy(lock)

    assert isinstance(twin, _OwnShapeRedisLock)
    assert twin.restored_from == 'custom'
    assert twin.holder_id != lock.holder_id


# --- behaviour 4.4.2 released that the hardening keeps ----------------------

_LONG_CHANNELS: dict[str, str] = {
    'ascii': 'a' * 8000,
    'e-acute': 'é' * 2000,
    'emoji': '\U0001f512' * 400,
    'quotes': '"' * 3000,
    'backslashes': '\\' * 3000,
    'control': '\x01' * 1000,
}


@pytest.mark.parametrize(
    'channel',
    list(_LONG_CHANNELS.values()),
    ids=list(_LONG_CHANNELS),
)
def test_holder_on_a_long_channel_answers_pings(channel: str) -> None:
    """A channel name of any length keeps its holder visible, as on 4.4.2.

    The ping carries the response channel, which starts with the lock
    channel, JSON-escaped: an ``e`` with an acute accent costs six
    characters and an emoji twelve. A frame bound that ignored the
    channel name made a healthy holder drop every honest ping, and the
    contender then treated it as crashed.
    """
    decoding, _raw = _fake_server_pair()
    holder: redis.RedisLock = redis.RedisLock(
        channel,
        connection=decoding,
        thread_sleep_time=0.01,
        interrupt_on_lost=False,
    )
    prober: redis.RedisLock = redis.RedisLock(
        channel,
        connection=decoding,
        unavailable_timeout=0.5,
    )
    holder.acquire()
    try:
        holders: list[redis.RedisLockHolder] = prober.probe(timeout=1)
        assert [h.holder_id for h in holders] == [holder.holder_id]
        with pytest.raises(exceptions.AlreadyLocked):
            prober.acquire(timeout=0.3, fail_when_locked=True)
        assert not holder.lost
        holder.ensure_held()
    finally:
        prober.release()
        holder.release()


def test_frame_bound_grows_with_the_escaped_channel_name() -> None:
    """The bound is the fixed allowance plus the channel as JSON writes it."""
    short: redis.RedisLock = redis.RedisLock('c')
    long: redis.RedisLock = redis.RedisLock('é' * 700)

    assert short._max_frame_chars() == redis._MAX_FRAME_CHARS + len('"c"')
    assert long._max_frame_chars() == redis._MAX_FRAME_CHARS + 2 + 6 * 700
    # The live channel counts, also when it was assigned after construction.
    short.channel = 'é' * 700
    assert short._max_frame_chars() == long._max_frame_chars()


def test_frame_far_beyond_a_long_channels_bound_is_dropped() -> None:
    """A long channel raises the bound, it does not remove it."""
    lock, published = _recording_lock()
    lock.channel = 'a' * 8000
    within: str = json.dumps({'response_channel': 'r', 'pad': 'x' * 8000})
    beyond: str = json.dumps({'response_channel': 'r', 'pad': 'x' * 100_000})
    assert redis._MAX_FRAME_CHARS < len(within) < lock._max_frame_chars()

    lock.channel_handler({'type': 'message', 'data': beyond})
    assert published == []
    lock.channel_handler({'type': 'message', 'data': within})
    assert [channel for channel, _ in published] == ['r']

    record: dict[str, typing.Any] = {
        'holder_id': 'b' * 32,
        'mode': 'shared',
        'protocol': redis.REDIS_LOCK_PROTOCOL_VERSION,
        'pad': 'x' * 8000,
    }
    assert not lock._parse_lock_response(json.dumps(record), 0).legacy
    record['pad'] = 'x' * 100_000
    assert lock._parse_lock_response(json.dumps(record), 0).legacy


def test_decode_frame_honours_the_callers_bound() -> None:
    """Without a bound the fixed allowance applies, with one the caller's."""
    payload: str = json.dumps({'pad': 'x' * 5000})

    assert redis._decode_frame(payload) is None
    assert redis._decode_frame(payload, 6000) == {'pad': 'x' * 5000}


#: Instance attributes `RedisLock.__init__` sets that 4.4.2 did not have.
#: Each holds `None` or a bool, so a saved instance dictionary pickles
#: with them. The private response client is deliberately not among
#: them: it lives outside the instance dictionary.
_ATTRIBUTES_NEWER_THAN_4_4_2: frozenset[str] = frozenset(
    {
        '_expected_ping_nonce',
        '_seen_ping_nonce',
        '_ping_handover',
        '_foreign_subscribers_warned',
        '_probe_saw_departure',
        '_departure_retries',
        '_retry_at_once',
        '_attempt_deadline',
        '_departure_retry_running',
    }
)
#: The instance dictionary of a new 4.4.2 lock, by name. The first
#: `release` adds ``pubsub``, which is a class attribute until then.
_ATTRIBUTES_OF_4_4_2: frozenset[str] = frozenset(
    {
        'channel',
        'check_interval',
        'close_connection',
        'connection',
        'fail_when_locked',
        'fencing',
        'flags',
        'holder_id',
        'interrupt_on_lost',
        'mode',
        'on_lost',
        'redis_kwargs',
        'self_check_interval',
        'subscription_connection_factory',
        'thread',
        'thread_sleep_time',
        'timeout',
        'unavailable_timeout',
        'writer_elected',
        '_fence_token',
        '_interrupt_on_lost_set',
        '_lock_state',
        '_lost_error',
        '_mode_lock',
        '_next_self_check',
        '_state_lock',
        '_subscription_client',
        '_subscription_pid',
    }
)


class _DictStateRedisLock(redis.RedisLock):
    """Restores a saved instance dictionary without the constructor."""

    def __setstate__(self, state: dict[str, typing.Any]) -> None:
        vars(self).update(state)
        self._state_lock = threading.RLock()
        self._mode_lock = threading.Lock()


def test_lock_restored_from_a_released_state_keeps_working() -> None:
    """A lock rebuilt from the attributes 4.4.2 had is a working lock.

    A subclass that saves its instance dictionary and restores it in
    ``__setstate__``, without the constructor, hands the lock exactly
    the attributes that existed when the state was saved. A state
    written by 4.4.2 has none of the attributes added since, and every
    ping, probe and release must still work without them.
    """
    decoding, _raw = _fake_server_pair()
    channel: str = str(random.random())
    template: redis.RedisLock = redis.RedisLock(
        channel,
        connection=decoding,
        thread_sleep_time=0.01,
        unavailable_timeout=0.5,
        interrupt_on_lost=False,
    )
    assert set(vars(template)) == (
        _ATTRIBUTES_OF_4_4_2 | _ATTRIBUTES_NEWER_THAN_4_4_2
    )
    state: dict[str, typing.Any] = {
        name: value
        for name, value in vars(template).items()
        if name not in _ATTRIBUTES_NEWER_THAN_4_4_2
        and name not in ('_state_lock', '_mode_lock')
    }
    lock: _DictStateRedisLock = _DictStateRedisLock.__new__(
        _DictStateRedisLock
    )
    lock.__setstate__(state)
    prober: redis.RedisLock = redis.RedisLock(
        channel,
        connection=decoding,
        unavailable_timeout=0.5,
    )

    lock.acquire()
    try:
        # A foreign ping, then the lock's own probe on its response client.
        holders: list[redis.RedisLockHolder] = prober.probe(timeout=1)
        assert [h.holder_id for h in holders] == [lock.holder_id]
        assert [h.holder_id for h in lock.probe(timeout=1)] == [lock.holder_id]
        with pytest.raises(exceptions.AlreadyLocked):
            prober.acquire(timeout=0.3, fail_when_locked=True)
        assert not lock.lost
        lock.ensure_held()
    finally:
        prober.release()
        lock.release()
    assert not lock.lost


class _ReleasedReplyRedisLock(redis.RedisLock):
    """Replaces the public ping hook and answers in the 4.4.2 reply shape.

    No ``super()`` call and no ``nonce`` in the reply: what a subclass
    written against 4.4.2 does when it publishes its own record.
    """

    def channel_handler(self, message: dict[str, str]) -> None:
        ping: dict[str, typing.Any] = json.loads(message['data'])
        self.get_connection().publish(
            ping['response_channel'],
            json.dumps(
                {
                    'holder_id': self.holder_id,
                    'mode': self.mode.value,
                    'protocol': redis.REDIS_LOCK_PROTOCOL_VERSION,
                    'elected': self.writer_elected,
                }
            ),
        )


def test_handler_override_without_super_passes_self_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replaced `channel_handler` keeps a self-checked lock, as on 4.4.2."""
    decoding, _raw = _fake_server_pair()
    channel: str = str(random.random())
    holder: _ReleasedReplyRedisLock = _ReleasedReplyRedisLock(
        channel,
        connection=decoding,
        thread_sleep_time=0.01,
        unavailable_timeout=_CHECK_BUDGET,
        self_check_interval=_CHECK_BUDGET,
        interrupt_on_lost=False,
    )
    outcomes: list[str] = _shared._record_self_check_outcomes(
        monkeypatch,
        holder,
    )
    contender: redis.RedisLock = redis.RedisLock(
        channel,
        connection=decoding,
        unavailable_timeout=0.5,
    )
    holder.acquire()
    try:
        assert [_passes_a_self_check(holder) for _ in range(3)] == [True] * 3
        assert outcomes[:3] == ['passed', 'passed', 'passed']
        assert not holder.lost
        holder.ensure_held()
        with pytest.raises(exceptions.AlreadyLocked):
            contender.acquire(timeout=0.3, fail_when_locked=True)
    finally:
        contender.release()
        holder.release()


def test_handler_override_without_super_wins_a_fenced_acquire() -> None:
    """A replaced `channel_handler` confirms its fenced grant, as on 4.4.2."""
    decoding, _raw = _fake_server_pair()
    lock: _ReleasedReplyRedisLock = _ReleasedReplyRedisLock(
        str(random.random()),
        connection=decoding,
        thread_sleep_time=0.01,
        unavailable_timeout=0.3,
        check_interval=0.01,
        fencing=True,
        interrupt_on_lost=False,
    )

    lock.acquire(timeout=1)
    try:
        assert lock.fence_token == 1
        lock.ensure_held()
    finally:
        lock.release()


def test_long_channel_passes_self_checks_and_a_fenced_acquire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The nonce of a ping longer than the fixed allowance is still seen."""
    decoding, _raw = _fake_server_pair()
    lock: redis.RedisLock = redis.RedisLock(
        'é' * 2000,
        connection=decoding,
        thread_sleep_time=0.01,
        unavailable_timeout=_CHECK_BUDGET,
        check_interval=0.01,
        self_check_interval=_CHECK_BUDGET,
        fencing=True,
        interrupt_on_lost=False,
    )
    outcomes: list[str] = _shared._record_self_check_outcomes(
        monkeypatch,
        lock,
    )

    lock.acquire(timeout=1)
    try:
        assert lock.fence_token == 1
        assert [_passes_a_self_check(lock) for _ in range(3)] == [True] * 3
        assert outcomes[:3] == ['passed', 'passed', 'passed']
        assert not lock.lost
    finally:
        lock.release()


# --- copies and pickles of subclasses, as 4.4.2 made them -------------------


def _decoding_clients(count: int) -> list[client.Redis]:
    """Return ``count`` decoding clients on one fake server."""
    server: fakeredis.FakeServer = fakeredis.FakeServer()
    return [
        fakeredis.FakeStrictRedis(server=server, decode_responses=True)
        for _ in range(count)
    ]


class _ReleasedDictStateRedisLock(redis.RedisLock):
    """Ships its instance dictionary the way a 4.4.2 subclass had to.

    The two thread locks are dropped and the four live objects are
    cleared, which were the only unpicklable values of a 4.4.2 lock.
    """

    def __getstate__(self) -> dict[str, typing.Any]:
        state: dict[str, typing.Any] = dict(vars(self))
        for name in ('_state_lock', '_mode_lock'):
            state.pop(name, None)
        for name in ('connection', 'thread', 'pubsub', '_subscription_client'):
            state[name] = None
        return state

    def __setstate__(self, state: dict[str, typing.Any]) -> None:
        vars(self).update(state)
        self._state_lock = threading.RLock()
        self._mode_lock = threading.Lock()


@pytest.mark.parametrize('protocol', _PICKLE_PROTOCOLS)
@pytest.mark.parametrize('held', [False, True], ids=['idle', 'held'])
def test_dict_state_subclass_pickles_next_to_a_live_response_client(
    protocol: int, held: bool
) -> None:
    """A probe or a fenced acquire leaves nothing unpicklable behind.

    Both derive the private response client. On 4.4.2 nothing of the
    kind existed, so a subclass that saved its instance dictionary
    pickled in every lock state.
    """
    first, second = _decoding_clients(2)
    channel: str = str(random.random())
    holder: redis.RedisLock = redis.RedisLock(
        channel,
        connection=first,
        thread_sleep_time=0.01,
        interrupt_on_lost=False,
    )
    lock: _ReleasedDictStateRedisLock = _ReleasedDictStateRedisLock(
        str(random.random()) if held else channel,
        connection=second,
        thread_sleep_time=0.01,
        unavailable_timeout=0.5,
        fencing=held,
        interrupt_on_lost=False,
    )
    holder.acquire()
    try:
        if held:
            lock.acquire(timeout=1)
        else:
            holders: list[redis.RedisLockHolder] = lock.probe(timeout=1)
            assert [h.holder_id for h in holders] == [holder.holder_id]
        assert redis._registered_response_client(lock) is not None

        # The payload is this test's own lock, pickled one line earlier.
        payload: bytes = pickle.dumps(lock, protocol)
        twin: _ReleasedDictStateRedisLock = pickle.loads(payload)  # noqa: S301

        assert b'_response_client' not in payload
        assert redis._registered_response_client(twin) is None
        # The state travelled as the subclass wrote it, as on 4.4.2.
        assert twin.holder_id == lock.holder_id
        assert twin.channel == lock.channel
        assert redis._registered_response_client(lock) is not None
        if held:
            assert not lock.lost
            lock.ensure_held()
    finally:
        lock.release()
        holder.release()


def test_idle_dict_state_subclass_deep_copies_after_a_probe() -> None:
    """The response client of an idle lock does not stop a deep copy."""
    first, second = _decoding_clients(2)
    channel: str = str(random.random())
    holder: redis.RedisLock = redis.RedisLock(
        channel,
        connection=first,
        thread_sleep_time=0.01,
        interrupt_on_lost=False,
    )
    lock: _ReleasedDictStateRedisLock = _ReleasedDictStateRedisLock(
        channel,
        connection=second,
        unavailable_timeout=0.5,
        interrupt_on_lost=False,
    )
    holder.acquire()
    try:
        lock.probe(timeout=1)
        assert redis._registered_response_client(lock) is not None

        twin: _ReleasedDictStateRedisLock = copy.deepcopy(lock)

        assert redis._registered_response_client(twin) is None
        assert redis._registered_response_client(lock) is not None
    finally:
        lock.release()
        holder.release()


#: The connection each rebuilt lock gets, by channel. A reduce hook can
#: only ship values that survive a deep copy, and a connection does not.
_REBUILD_CONNECTIONS: dict[str, client.Redis] = {}
#: Every lock `_rebuild_lock` built, in order.
_REBUILT: list[redis.RedisLock] = []


def _rebuild_lock(
    lock_type: type[redis.RedisLock], channel: str
) -> redis.RedisLock:
    """Build a lock the way a subclass's own reduce hook asks for."""
    lock: redis.RedisLock = lock_type(
        channel,
        connection=_REBUILD_CONNECTIONS[channel],
        unavailable_timeout=0.5,
        interrupt_on_lost=False,
    )
    _REBUILT.append(lock)
    return lock


class _ReduceRedisLock(redis.RedisLock):
    """Rebuilds from its channel through ``__reduce__``."""

    def __reduce__(self) -> tuple[typing.Any, ...]:
        return _rebuild_lock, (type(self), self.channel)


class _ReduceExRedisLock(redis.RedisLock):
    """Rebuilds from its channel through ``__reduce_ex__``."""

    def __reduce_ex__(self, protocol: typing.SupportsIndex) -> typing.Any:
        del protocol
        return _rebuild_lock, (type(self), self.channel)


class _ReduceAndConfigStateRedisLock(redis.RedisLock):
    """Describes itself in ``__getstate__`` and rebuilds in ``__reduce__``."""

    def __getstate__(self) -> dict[str, typing.Any]:
        return {'channel': self.channel}

    def __reduce__(self) -> tuple[typing.Any, ...]:
        return _rebuild_lock, (type(self), self.__getstate__()['channel'])


@pytest.fixture
def rebuilt_locks() -> typing.Iterator[list[redis.RedisLock]]:
    """The locks `_rebuild_lock` builds during one test."""
    _REBUILT.clear()
    _REBUILD_CONNECTIONS.clear()
    yield _REBUILT
    for lock in _REBUILT:
        lock.release()
    _REBUILT.clear()
    _REBUILD_CONNECTIONS.clear()


@pytest.mark.parametrize(
    'lock_type',
    [_ReduceRedisLock, _ReduceExRedisLock, _ReduceAndConfigStateRedisLock],
)
@pytest.mark.parametrize('held', [False, True], ids=['idle', 'held'])
@pytest.mark.parametrize('operation', [copy.copy, copy.deepcopy])
def test_copy_of_a_subclass_with_its_own_reduce_hook_goes_through_it(
    rebuilt_locks: list[redis.RedisLock],
    lock_type: type[redis.RedisLock],
    held: bool,
    operation: typing.Callable[[redis.RedisLock], redis.RedisLock],
) -> None:
    """The subclass's reduce hook builds the twin, idle or held.

    That is how ``copy.copy`` and ``copy.deepcopy`` treated such a
    subclass on 4.4.2: the hook decides what the twin is, and the twin
    it returns is handed back untouched.
    """
    first, second = _decoding_clients(2)
    channel: str = str(random.random())
    _REBUILD_CONNECTIONS[channel] = second
    lock: redis.RedisLock = lock_type(
        channel,
        connection=first,
        thread_sleep_time=0.01,
        interrupt_on_lost=False,
    )
    if held:
        lock.acquire()
    try:
        twin: redis.RedisLock = operation(lock)

        assert rebuilt_locks == [twin]
        assert type(twin) is lock_type
        assert twin.connection is second
        assert twin.pubsub is None
        if held:
            with pytest.raises(exceptions.AlreadyLocked):
                twin.acquire(timeout=0.3, fail_when_locked=True)
            assert not lock.lost
            lock.ensure_held()
        else:
            twin.acquire()
            assert twin._get_subscriber_count(second) == 1
    finally:
        lock.release()


class _TaggedDictStateRedisLock(_ReleasedDictStateRedisLock):
    """A dictionary-state subclass with mutable attributes of its own."""

    def __init__(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        super().__init__(*args, **kwargs)
        self.tags: list[str] = ['spam']
        self.meta: dict[str, dict[str, str]] = {'owner': {'team': 'eggs'}}


class _Job:
    """Holds a lock and one of the lock's own lists under a second name."""

    def __init__(self, lock: _TaggedDictStateRedisLock) -> None:
        self.lock: _TaggedDictStateRedisLock = lock
        self.same_tags: list[str] = lock.tags


def test_deepcopy_of_a_state_hook_subclass_is_deep() -> None:
    """A deep copy copies the state the subclass hands out, as on 4.4.2.

    The twin shares no mutable value with the original, and the memo
    keeps an object that is referenced twice a single object in the
    clone. The twin still is a holder of its own.
    """
    decoding, _raw = _fake_server_pair()
    lock: _TaggedDictStateRedisLock = _TaggedDictStateRedisLock(
        str(random.random()),
        connection=decoding,
        interrupt_on_lost=False,
    )

    twin: _TaggedDictStateRedisLock = copy.deepcopy(lock)

    assert twin.tags == ['spam']
    assert twin.tags is not lock.tags
    assert twin.meta['owner'] is not lock.meta['owner']
    assert twin.redis_kwargs is not lock.redis_kwargs
    twin.tags.append('ham')
    twin.redis_kwargs['db'] = 7
    assert lock.tags == ['spam']
    assert 'db' not in lock.redis_kwargs
    assert twin.holder_id != lock.holder_id
    assert twin._state_lock is not lock._state_lock

    job: _Job = _Job(lock)
    clone: _Job = copy.deepcopy(job)

    assert clone.lock is not lock
    assert clone.lock.tags is not lock.tags
    assert clone.same_tags is clone.lock.tags
    # The twin is a working lock once it has a connection of its own.
    twin.connection = decoding
    twin.acquire()
    try:
        assert twin._get_subscriber_count(decoding) == 1
    finally:
        twin.release()


def test_deepcopy_of_the_base_class_shares_only_the_connection() -> None:
    """The base class deep-copies its configuration and keeps the client."""
    decoding, _raw = _fake_server_pair()
    kwargs: dict[str, typing.Any] = {'client_name': 'spam'}
    lock: redis.RedisLock = redis.RedisLock(
        str(random.random()),
        connection=decoding,
        redis_kwargs=kwargs,
        flags=portalocker.LockFlags.SHARED,
    )

    twin: redis.RedisLock = copy.deepcopy(lock)

    assert twin.redis_kwargs == lock.redis_kwargs
    assert twin.redis_kwargs is not lock.redis_kwargs
    assert twin.connection is decoding
    assert twin.holder_id != lock.holder_id
    assert twin._state_lock is not lock._state_lock
    assert twin._mode_lock is not lock._mode_lock
    lock.acquire()
    try:
        twin.acquire()
        try:
            assert lock._get_subscriber_count(decoding) == 2
        finally:
            twin.release()
    finally:
        lock.release()


class _OwnCopyRedisLock(redis.RedisLock):
    """Has a ``__copy__`` of its own, which a deep copy must not call."""

    def __copy__(self) -> _OwnCopyRedisLock:
        raise AssertionError('a deep copy went through __copy__')


def test_deepcopy_does_not_call_a_subclass_copy() -> None:
    """``copy.deepcopy`` never dispatched to ``__copy__`` on 4.4.2."""
    decoding, _raw = _fake_server_pair()
    lock: _OwnCopyRedisLock = _OwnCopyRedisLock(
        str(random.random()),
        connection=decoding,
    )

    twin: _OwnCopyRedisLock = copy.deepcopy(lock)

    assert type(twin) is _OwnCopyRedisLock
    assert twin.connection is decoding
    assert twin.holder_id != lock.holder_id


def test_copy_hooks_exist_only_on_the_default_reduce_path() -> None:
    """A class with its own reduce hook has no copy hook to find.

    ``copy.copy`` and ``copy.deepcopy`` look the hooks up with
    ``getattr``, on the class and on the instance. Finding none is what
    sends them to the reduce hook.
    """
    lock: redis.RedisLock = redis.RedisLock(str(random.random()))
    reducing: _ReduceRedisLock = _ReduceRedisLock(str(random.random()))

    assert isinstance(redis.RedisLock.__copy__(lock), redis.RedisLock)
    assert isinstance(lock.__deepcopy__({}), redis.RedisLock)
    for lock_type in (
        _ReduceRedisLock,
        _ReduceExRedisLock,
        _ReduceAndConfigStateRedisLock,
    ):
        assert not hasattr(lock_type, '__copy__')
        assert not hasattr(lock_type, '__deepcopy__')
    assert not hasattr(reducing, '__copy__')
    with pytest.raises(AttributeError, match='own reduce hook'):
        reducing.__deepcopy__({})


class _CopyregRedisLock(redis.RedisLock):
    """Has no hook of its own: a test registers a reducer for it."""


def _reduce_copyreg_lock(lock: _CopyregRedisLock) -> tuple[typing.Any, ...]:
    return _rebuild_lock, (type(lock), lock.channel)


@pytest.mark.parametrize('operation', [copy.copy, copy.deepcopy])
def test_copy_of_a_class_with_a_copyreg_reducer_goes_through_it(
    rebuilt_locks: list[redis.RedisLock],
    monkeypatch: pytest.MonkeyPatch,
    operation: typing.Callable[[redis.RedisLock], redis.RedisLock],
) -> None:
    """A reducer in ``copyreg.dispatch_table`` builds the twin, as on 4.4.2."""
    assert hasattr(_CopyregRedisLock, '__copy__')
    monkeypatch.setitem(
        copyreg.dispatch_table,
        _CopyregRedisLock,
        _reduce_copyreg_lock,
    )
    first, second = _decoding_clients(2)
    channel: str = str(random.random())
    _REBUILD_CONNECTIONS[channel] = second
    lock: _CopyregRedisLock = _CopyregRedisLock(
        channel,
        connection=first,
        interrupt_on_lost=False,
    )
    lock.acquire()
    try:
        twin: redis.RedisLock = operation(lock)

        assert not hasattr(_CopyregRedisLock, '__copy__')
        assert rebuilt_locks == [twin]
        assert twin.connection is second
        assert not lock.lost
        lock.ensure_held()
    finally:
        lock.release()


def test_response_client_is_kept_off_the_instance() -> None:
    """The response client is found by lock identity, not in the state."""
    decoding, _raw = _fake_server_pair()
    lock: redis.RedisLock = redis.RedisLock(
        str(random.random()),
        connection=decoding,
    )

    response_client: client.Redis = lock._get_response_client(decoding)

    assert redis._registered_response_client(lock) is response_client
    assert '_response_client' not in vars(lock)
    assert redis._response_clients[id(lock)][1] is response_client
    assert redis._registered_response_client(copy.copy(lock)) is None
    assert redis._registered_response_client(copy.deepcopy(lock)) is None
    lock.release()
    assert id(lock) not in redis._response_clients
    assert redis._registered_response_client(lock) is None


def test_response_client_entry_of_another_lock_is_not_used() -> None:
    """An entry found under a reused identity belongs to nobody."""
    decoding, _raw = _fake_server_pair()
    lock: redis.RedisLock = redis.RedisLock(str(random.random()))
    other: redis.RedisLock = redis.RedisLock(str(random.random()))
    stale: weakref.ReferenceType[redis.RedisLock] = weakref.ref(other)
    redis._response_clients[id(lock)] = (stale, decoding)
    try:
        assert redis._registered_response_client(lock) is None
        # The callback of a different entry leaves this one alone.
        redis._forget_response_client(id(lock), weakref.ref(lock))
        assert redis._response_clients[id(lock)][0] is stale
        redis._forget_response_client(id(lock), stale)
        assert id(lock) not in redis._response_clients
    finally:
        redis._response_clients.pop(id(lock), None)


class _UnreleasedRedisLock(redis.RedisLock):
    """A lock whose finaliser never reaches `release`."""

    def __del__(self) -> None:
        return None


def test_response_client_entry_dies_with_an_unreleased_lock() -> None:
    """A lock collected without a release leaves no entry behind."""
    decoding, _raw = _fake_server_pair()
    lock: _UnreleasedRedisLock = _UnreleasedRedisLock(
        str(random.random()),
        connection=decoding,
    )
    response_client: client.Redis = lock._get_response_client(decoding)
    key: int = id(lock)
    assert key in redis._response_clients

    del lock
    # More than one pass, because PyPy runs the weak reference callback
    # of a collected object some time after the collection itself.
    for _ in range(3):
        gc.collect()

    assert key not in redis._response_clients
    response_client.close()
    response_client.connection_pool.disconnect()


class _ConfigStateOnlyRedisLock(redis.RedisLock):
    """Hands out its configuration and restores it by the default."""

    def __getstate__(self) -> dict[str, typing.Any]:
        return {'channel': self.channel, 'timeout': self.timeout}


@pytest.mark.parametrize('operation', [copy.copy, copy.deepcopy])
def test_copy_adds_nothing_to_the_state_a_subclass_hands_out(
    operation: typing.Callable[[redis.RedisLock], redis.RedisLock],
) -> None:
    """The twin holds what the subclass's state held, as on 4.4.2.

    Such a twin is not a working lock, and it was not one on 4.4.2. It
    is what the subclass asked for, and it stays out of the fork hook,
    which needs the two Python locks it does not have.
    """
    lock: _ConfigStateOnlyRedisLock = _ConfigStateOnlyRedisLock(
        str(random.random()),
        timeout=0.25,
    )

    twin: redis.RedisLock = operation(lock)

    assert vars(twin) == {'channel': lock.channel, 'timeout': 0.25}
    assert twin not in utils._live_locks


class _SelfConnectingRedisLock(redis.RedisLock):
    """Restores through the constructor with a connection of its own."""

    def __getstate__(self) -> dict[str, typing.Any]:
        return {'channel': self.channel}

    def __setstate__(self, state: dict[str, typing.Any]) -> None:
        redis.RedisLock.__init__(
            self,
            state['channel'],
            connection=_REBUILD_CONNECTIONS[state['channel']],
        )


@pytest.mark.parametrize('operation', [copy.copy, copy.deepcopy])
def test_copy_keeps_the_connection_a_subclass_setstate_made(
    rebuilt_locks: list[redis.RedisLock],
    operation: typing.Callable[[redis.RedisLock], redis.RedisLock],
) -> None:
    """Only the original's own connection is taken from a twin.

    The original here would create its connection itself, and the twin
    got one from ``__setstate__``. That one is the twin's to keep, as on
    4.4.2.
    """
    del rebuilt_locks
    decoding, _raw = _fake_server_pair()
    channel: str = str(random.random())
    _REBUILD_CONNECTIONS[channel] = decoding
    lock: _SelfConnectingRedisLock = _SelfConnectingRedisLock(channel)
    assert lock.close_connection

    twin: redis.RedisLock = operation(lock)

    assert twin.connection is decoding
    assert not twin.close_connection
    assert twin.holder_id != lock.holder_id
    twin.acquire()
    try:
        assert twin._get_subscriber_count(decoding) == 1
    finally:
        twin.release()


@pytest.mark.parametrize('operation', [copy.copy, copy.deepcopy])
def test_copy_drops_a_live_connection_the_original_created(
    operation: typing.Callable[[redis.RedisLock], redis.RedisLock],
) -> None:
    """A twin never holds a connection the original will close."""
    decoding, _raw = _fake_server_pair()
    lock: redis.RedisLock = redis.RedisLock(str(random.random()))
    # What `get_connection` leaves on a lock that was given no connection.
    lock.connection = decoding
    assert lock.close_connection

    twin: redis.RedisLock = operation(lock)

    assert twin.connection is None
    assert lock.connection is decoding
    lock.release()


def test_deepcopy_leaves_no_entry_of_its_own_in_the_memo() -> None:
    """What is handed over by reference is taken out of the memo again."""
    decoding, _raw = _fake_server_pair()
    lock: redis.RedisLock = redis.RedisLock(
        str(random.random()),
        connection=decoding,
    )
    memo: dict[int, typing.Any] = {}

    twin: redis.RedisLock = copy.deepcopy(lock, memo)

    assert memo[id(lock)] is twin
    for shared in (decoding, lock._state_lock, lock._mode_lock):
        assert id(shared) not in memo


def test_deepcopy_uses_a_connection_the_memo_already_copied() -> None:
    """A connection the surrounding deep copy replaced is the twin's."""
    first, second = _decoding_clients(2)
    lock: redis.RedisLock = redis.RedisLock(
        str(random.random()),
        connection=first,
    )
    memo: dict[int, typing.Any] = {id(first): second}

    twin: redis.RedisLock = copy.deepcopy(lock, memo)

    assert twin.connection is second
    assert memo[id(first)] is second


class _NoStateRedisLock(redis.RedisLock):
    """Hands out no state at all and counts every restore."""

    restored: typing.ClassVar[int] = 0

    def __getstate__(self) -> None:
        return None

    def __setstate__(self, state: typing.Any) -> None:
        del state
        type(self).restored += 1


@pytest.mark.parametrize('operation', [copy.copy, copy.deepcopy])
def test_copy_of_a_subclass_without_state_restores_nothing(
    operation: typing.Callable[[redis.RedisLock], redis.RedisLock],
) -> None:
    """A ``__getstate__`` that returns `None` skips ``__setstate__``."""
    _NoStateRedisLock.restored = 0
    lock: _NoStateRedisLock = _NoStateRedisLock(str(random.random()))

    twin: redis.RedisLock = operation(lock)

    assert type(twin) is _NoStateRedisLock
    assert vars(twin) == {}
    assert _NoStateRedisLock.restored == 0


# --- three more subclass shapes that worked on 4.4.2 ------------------------


class _SetattrDictStateRedisLock(_ReleasedDictStateRedisLock):
    """Dictionary state hooks and a ``__setattr__`` that fills ``__dict__``.

    Every assignment on an instance lands in the instance dictionary,
    also an assignment to a name the class defines as a property.
    """

    #: The name of every assignment made on an instance, in order.
    assigned: typing.ClassVar[list[str]] = []

    def __setattr__(self, name: str, value: typing.Any) -> None:
        type(self).assigned.append(name)
        vars(self)[name] = value


@pytest.mark.parametrize('state', ['probed', 'fenced', 'self-checked'])
def test_setattr_dict_subclass_pickles_next_to_a_live_response_client(
    state: str,
) -> None:
    """A ``__setattr__`` of the subclass never receives the response client.

    On 4.4.2 such a subclass pickled in every lock state, because the
    library assigned nothing unpicklable besides the values its
    ``__getstate__`` clears.
    """
    first, second = _decoding_clients(2)
    channel: str = str(random.random())
    holder: redis.RedisLock = redis.RedisLock(
        channel,
        connection=first,
        thread_sleep_time=0.01,
        interrupt_on_lost=False,
    )
    # The first self-check of a lock builds the connection its reply is
    # read on, inside the time the check may take. On a loaded machine
    # that needs more than a tenth of a second, so the self-checked lock
    # gets a whole second for it.
    self_checked: bool = state == 'self-checked'
    lock: _SetattrDictStateRedisLock = _SetattrDictStateRedisLock(
        channel if state == 'probed' else str(random.random()),
        connection=second,
        thread_sleep_time=0.01,
        unavailable_timeout=1 if self_checked else 0.5,
        fencing=state == 'fenced',
        self_check_interval=1 if self_checked else None,
        interrupt_on_lost=False,
    )
    holder.acquire()
    try:
        if state == 'probed':
            lock.probe(timeout=1)
        else:
            lock.acquire(timeout=1)
        if self_checked:
            # A passed self-check moves the deadline of the next one.
            deadline: float = lock._next_self_check
            assert _wait_for(
                lambda: lock._next_self_check > deadline or lock.lost
            )
            assert not lock.lost

        # The payload is this test's own lock, pickled one line earlier.
        payload: bytes = pickle.dumps(lock)
        twin: _SetattrDictStateRedisLock = pickle.loads(payload)  # noqa: S301

        assert '_response_client' not in vars(lock)
        assert redis._registered_response_client(lock) is not None
        assert redis._registered_response_client(twin) is None
        assert twin.holder_id == lock.holder_id
        if state == 'probed':
            assert (
                redis._registered_response_client(copy.deepcopy(lock)) is None
            )
    finally:
        lock.release()
        holder.release()


def test_response_client_never_passes_through_a_subclass_setattr() -> None:
    """One lock keeps one response client, whatever ``__setattr__`` does.

    The client stays out of the instance dictionary from the constructor
    to `release`, every probe reads on the same one, a twin starts
    without one and `release` closes it.
    """
    first, second = _decoding_clients(2)
    channel: str = str(random.random())
    holder: redis.RedisLock = redis.RedisLock(
        channel,
        connection=first,
        thread_sleep_time=0.01,
        interrupt_on_lost=False,
    )
    _SetattrDictStateRedisLock.assigned.clear()
    lock: _SetattrDictStateRedisLock = _SetattrDictStateRedisLock(
        channel,
        connection=second,
        unavailable_timeout=0.5,
        interrupt_on_lost=False,
    )
    closed: list[client.Redis] = []
    holder.acquire()
    try:
        assert '_response_client' not in vars(lock)

        lock.probe(timeout=1)
        response_client: client.Redis | None = (
            redis._registered_response_client(lock)
        )
        assert response_client is not None
        lock.probe(timeout=1)
        assert redis._registered_response_client(lock) is response_client
        assert redis._response_clients[id(lock)][1] is response_client
        assert redis._registered_response_client(copy.copy(lock)) is None

        close: typing.Callable[[], None] = response_client.close

        def recording_close() -> None:
            closed.append(response_client)
            close()

        setattr(response_client, 'close', recording_close)  # noqa: B010
        lock.release()

        assert closed == [response_client]
        assert id(lock) not in redis._response_clients
        assert '_response_client' not in vars(lock)
        assert '_response_client' not in _SetattrDictStateRedisLock.assigned
    finally:
        lock.release()
        holder.release()


# --- the name `_response_client` belongs to the subclass -------------------


class _OwnObject:
    """What a subclass keeps under the name ``_response_client``.

    It is no Redis client. It has no attributes and records every name
    it is asked for, so a library that reads it as its reply client
    shows up in `asked`.
    """

    def __init__(self) -> None:
        self.asked: list[str] = []

    def __getattr__(self, name: str) -> typing.Any:
        if not name.startswith('__'):
            self.asked.append(name)
        raise AttributeError(name)


#: What `_own_name` returns for a lock that has nothing under the name.
_ABSENT: typing.Final[object] = object()


def _own_name(lock: redis.RedisLock) -> typing.Any:
    """Return what ``lock`` reads under the name, or `_ABSENT`."""
    return getattr(lock, '_response_client', _ABSENT)


class _EmptySlotRedisLock(redis.RedisLock):
    """A slot of that name, which the class never fills."""

    __slots__ = ('_response_client',)


class _NonePropertyRedisLock(redis.RedisLock):
    """A property of that name that reads `None`."""

    @property
    def _response_client(self) -> None:
        return None


class _OwnPropertyRedisLock(redis.RedisLock):
    """A property of that name over an object of the class's own."""

    def __init__(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        super().__init__(*args, **kwargs)
        self.mine: _OwnObject = _OwnObject()

    @property
    def _response_client(self) -> _OwnObject:
        return self.mine


class _NoneClassAttributeRedisLock(redis.RedisLock):
    """A class attribute of that name that is `None`."""

    _response_client: None = None


class _OwnClassAttributeRedisLock(redis.RedisLock):
    """A class attribute of that name holding an object of the class."""

    mine: typing.ClassVar[_OwnObject] = _OwnObject()
    _response_client: typing.ClassVar[_OwnObject] = mine


class _AssignedAfterRedisLock(redis.RedisLock):
    """Assigns the name once the base constructor is done."""

    def __init__(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        super().__init__(*args, **kwargs)
        self.mine: _OwnObject = _OwnObject()
        self._response_client: _OwnObject = self.mine


class _AssignedBeforeRedisLock(redis.RedisLock):
    """Assigns the name before the base constructor runs."""

    def __init__(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        self.mine: _OwnObject = _OwnObject()
        self._response_client: _OwnObject = self.mine
        super().__init__(*args, **kwargs)


class _InstanceDictionaryRedisLock(redis.RedisLock):
    """Puts the name in the instance dictionary without an assignment."""

    def __init__(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        super().__init__(*args, **kwargs)
        self.mine: _OwnObject = _OwnObject()
        vars(self)['_response_client'] = self.mine


class _SetattrAssignedRedisLock(redis.RedisLock):
    """Assigns the name through a ``__setattr__`` that fills ``__dict__``."""

    def __init__(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        super().__init__(*args, **kwargs)
        self.mine: _OwnObject = _OwnObject()
        self._response_client: _OwnObject = self.mine

    def __setattr__(self, name: str, value: typing.Any) -> None:
        vars(self)[name] = value


@pytest.mark.parametrize(
    ('lock_class', 'reads', 'in_instance_dictionary'),
    [
        (_EmptySlotRedisLock, 'nothing', False),
        (_NonePropertyRedisLock, 'none', False),
        (_OwnPropertyRedisLock, 'own', False),
        (_NoneClassAttributeRedisLock, 'none', False),
        (_OwnClassAttributeRedisLock, 'own', False),
        (_AssignedAfterRedisLock, 'own', True),
        (_AssignedBeforeRedisLock, 'own', True),
        (_InstanceDictionaryRedisLock, 'own', True),
        (_SetattrAssignedRedisLock, 'own', True),
    ],
    ids=[
        'empty-slot',
        'none-property',
        'own-property',
        'none-class-attribute',
        'own-class-attribute',
        'assigned-after-init',
        'assigned-before-init',
        'instance-dictionary',
        'setattr-into-dict',
    ],
)
def test_response_client_name_belongs_to_the_subclass(
    lock_class: type[redis.RedisLock],
    reads: str,
    in_instance_dictionary: bool,
) -> None:
    """A subclass may use the name ``_response_client`` for its own ends.

    4.4.2 has no attribute of that name, so a class written against it
    is free to keep something of its own there. The library reads its
    reply client from the registry only: the lock probes, checks itself
    and releases like the base class, on one reply client that
    `release` closes, and what the class keeps under the name is never
    read, called, replaced or closed.
    """
    first, second = _decoding_clients(2)
    channel: str = str(random.random())
    holder: redis.RedisLock = redis.RedisLock(
        channel,
        connection=first,
        thread_sleep_time=0.01,
        interrupt_on_lost=False,
    )
    _OwnClassAttributeRedisLock.mine.asked.clear()
    lock: redis.RedisLock = lock_class(
        channel,
        connection=second,
        thread_sleep_time=0.01,
        unavailable_timeout=_CHECK_BUDGET,
        self_check_interval=_CHECK_BUDGET,
        interrupt_on_lost=False,
    )
    mine: _OwnObject | None = getattr(lock, 'mine', None)
    expected: typing.Any = {'nothing': _ABSENT, 'none': None, 'own': mine}[
        reads
    ]
    closed: list[client.Redis] = []
    holder.acquire()
    try:
        assert _own_name(lock) is expected
        assert ('_response_client' in vars(lock)) is in_instance_dictionary
        assert redis._registered_response_client(lock) is None

        # Idle: every probe reads on the same reply client of the library.
        assert [found.holder_id for found in lock.probe(timeout=1)] == [
            holder.holder_id
        ]
        response_client: client.Redis | None = (
            redis._registered_response_client(lock)
        )
        assert isinstance(response_client, client.Redis)
        lock.probe(timeout=1)
        assert redis._registered_response_client(lock) is response_client
        assert redis._registered_response_client(copy.copy(lock)) is None
        assert _own_name(lock) is expected

        close: typing.Callable[[], None] = response_client.close

        def recording_close() -> None:
            closed.append(response_client)
            close()

        setattr(response_client, 'close', recording_close)  # noqa: B010
        lock.release()

        assert closed == [response_client]
        assert redis._registered_response_client(lock) is None
        assert _own_name(lock) is expected

        # Held: a self-check passes on a reply client of the library.
        holder.release()
        lock.acquire(timeout=1)
        assert _passes_a_self_check(lock)
        assert not lock.lost
        assert isinstance(
            redis._registered_response_client(lock), client.Redis
        )
        assert _own_name(lock) is expected
        lock.release()

        assert redis._registered_response_client(lock) is None
        assert _own_name(lock) is expected
        assert ('_response_client' in vars(lock)) is in_instance_dictionary
        assert mine is None or mine.asked == []
    finally:
        lock.release()
        holder.release()


def test_base_class_does_not_define_the_response_client_name() -> None:
    """The name can be assigned, read and deleted as on 4.4.2.

    An assignment lands in the instance dictionary and stays what the
    caller put there, a deletion removes it, and neither reaches the
    reply client the library keeps for the lock.
    """
    decoding, _raw = _fake_server_pair()
    lock: redis.RedisLock = redis.RedisLock(
        str(random.random()),
        connection=decoding,
    )
    mine: _OwnObject = _OwnObject()
    try:
        assert not hasattr(redis.RedisLock, '_response_client')
        assert _own_name(lock) is _ABSENT

        setattr(lock, '_response_client', mine)  # noqa: B010
        assert vars(lock)['_response_client'] is mine
        assert redis._registered_response_client(lock) is None

        response_client: client.Redis = lock._get_response_client(decoding)
        assert response_client is not decoding
        assert redis._registered_response_client(lock) is response_client
        assert _own_name(lock) is mine

        delattr(lock, '_response_client')  # noqa: B043
        assert _own_name(lock) is _ABSENT
        assert redis._registered_response_client(lock) is response_client

        lock.release()
        assert _own_name(lock) is _ABSENT
        assert redis._registered_response_client(lock) is None
        assert mine.asked == []
    finally:
        lock.release()


class _SlotStateOnlyRedisLock(redis.RedisLock):
    """Hands out its slot value and no instance dictionary."""

    __slots__ = ('extra',)
    extra: str

    def __getstate__(self) -> tuple[None, dict[str, str]]:
        return None, {'extra': self.extra}


class _DictStateOnlyRedisLock(redis.RedisLock):
    """Hands out its instance dictionary and no slot values."""

    __slots__ = ('extra',)
    extra: str

    def __getstate__(self) -> tuple[dict[str, typing.Any], None]:
        return dict(vars(self)), None


class _PairsStateRedisLock(redis.RedisLock):
    """Hands out three name and value pairs, which is no two-part state."""

    def __getstate__(self) -> tuple[tuple[str, typing.Any], ...]:
        return (
            ('channel', self.channel),
            ('timeout', self.timeout),
            ('flags', self.flags),
        )


@pytest.mark.parametrize('operation', [copy.copy, copy.deepcopy])
def test_copy_restores_slots_from_a_state_without_a_dictionary(
    operation: typing.Callable[[redis.RedisLock], redis.RedisLock],
) -> None:
    """A dictionary part of `None` is left alone, as ``copy`` reads it.

    On 4.4.2 the twin of such a subclass had the slot value and an
    empty instance dictionary.
    """
    lock: _SlotStateOnlyRedisLock = _SlotStateOnlyRedisLock(
        str(random.random())
    )
    lock.extra = 'spam'

    twin: redis.RedisLock = operation(lock)

    assert isinstance(twin, _SlotStateOnlyRedisLock)
    assert twin.extra == 'spam'
    assert vars(twin) == {}


@pytest.mark.parametrize('operation', [copy.copy, copy.deepcopy])
def test_copy_restores_the_dictionary_from_a_state_without_slots(
    operation: typing.Callable[[redis.RedisLock], redis.RedisLock],
) -> None:
    """A slot part of `None` is left alone, as ``copy`` reads it."""
    lock: _DictStateOnlyRedisLock = _DictStateOnlyRedisLock(
        str(random.random())
    )
    lock.extra = 'spam'

    twin: redis.RedisLock = operation(lock)

    assert isinstance(twin, _DictStateOnlyRedisLock)
    assert twin.channel == lock.channel
    assert set(vars(twin)) == set(vars(lock))
    assert not hasattr(twin, 'extra')


@pytest.mark.parametrize('operation', [copy.copy, copy.deepcopy])
def test_copy_reads_only_a_pair_as_a_two_part_state(
    operation: typing.Callable[[redis.RedisLock], redis.RedisLock],
) -> None:
    """A tuple of another length updates the dictionary, as in ``copy``."""
    lock: _PairsStateRedisLock = _PairsStateRedisLock(
        str(random.random()),
        timeout=0.25,
    )

    twin: redis.RedisLock = operation(lock)

    assert vars(twin) == {
        'channel': lock.channel,
        'timeout': 0.25,
        'flags': lock.flags,
    }


class _UnhashableRedisLock(redis.RedisLock):
    """Skips the base constructor and compares by channel without a hash.

    Defining ``__eq__`` alone sets ``__hash__`` to `None`. The base
    constructor registers the lock in a set, so only a subclass that
    fills in its attributes by hand could be built this way on 4.4.2.
    """

    def __init__(self, channel: str, connection: client.Redis) -> None:
        template: redis.RedisLock = redis.RedisLock(
            channel,
            connection=connection,
            interrupt_on_lost=False,
        )
        vars(self).update(vars(template))
        self._state_lock = threading.RLock()
        self._mode_lock = threading.Lock()

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, _UnhashableRedisLock)
            and other.channel == self.channel
        )


@pytest.mark.parametrize('operation', [copy.copy, copy.deepcopy])
def test_copy_of_an_unhashable_lock_returns_a_working_twin(
    operation: typing.Callable[[redis.RedisLock], redis.RedisLock],
) -> None:
    """A class that cannot be hashed is copied, as ``copy.copy`` did on 4.4.2.

    The twin stays out of the fork hook's set, where a lock that never
    ran the base constructor was not registered on 4.4.2 either.
    """
    decoding, _raw = _fake_server_pair()
    lock: _UnhashableRedisLock = _UnhashableRedisLock(
        str(random.random()),
        decoding,
    )
    with pytest.raises(TypeError):
        hash(lock)

    twin: redis.RedisLock = operation(lock)

    assert type(twin) is _UnhashableRedisLock
    assert twin.connection is decoding
    assert all(member is not twin for member in list(utils._live_locks))
    twin.acquire()
    try:
        assert twin._get_subscriber_count(decoding) == 1
    finally:
        twin.release()


# --- one lock object used by several threads -----------------------------

#: Seconds a parked thread waits for its counterpart before the test
#: fails. Nothing waits this long when the test passes.
_PARK_TIMEOUT: float = 10.0


class _ReleaseAtThePing:
    """Releases a lock on a second thread while its probe is in flight.

    Another lock holds the channel. The command connection of the lock
    under test publishes through `ping`, and the connection of the
    holder through `reply`. At the first ping `ping` runs ``release``
    of the lock under test on a second thread, to completion, lets the
    ping out and returns only after the holder has published its reply.
    The probing thread is parked in `ping` for all of that, so the
    order of the three events never depends on timing.
    """

    def __init__(self) -> None:
        server: fakeredis.FakeServer = fakeredis.FakeServer()
        holder_connection: client.Redis = fakeredis.FakeStrictRedis(
            server=server,
            decode_responses=True,
        )
        connection: client.Redis = fakeredis.FakeStrictRedis(
            server=server,
            decode_responses=True,
        )
        channel: str = str(random.random())
        self.holder: redis.RedisLock = redis.RedisLock(
            channel,
            connection=holder_connection,
        )
        self.lock: redis.RedisLock = redis.RedisLock(
            channel,
            connection=connection,
        )
        #: Subscribers the reply of the holder reached, per reply.
        self.receivers: list[int] = []
        self.release_errors: list[BaseException] = []
        self._response_channels: list[str] = []
        self._answered: threading.Event = threading.Event()
        self._holder_connection: client.Redis = holder_connection
        self._publish_ping: typing.Callable[..., int] = connection.publish
        self._publish_reply: typing.Callable[..., int] = (
            holder_connection.publish
        )
        setattr(connection, 'publish', self.ping)  # noqa: B010
        setattr(holder_connection, 'publish', self.reply)  # noqa: B010

    def _release(self) -> None:
        try:
            self.lock.release()
        except BaseException as error:  # noqa: BLE001 - reported by the test
            self.release_errors.append(error)

    def ping(self, channel: str, message: str) -> int:
        """Publish for the lock under test, releasing it at the first ping."""
        if channel != self.lock.channel or self._response_channels:
            return self._publish_ping(channel, message)
        self._response_channels.append(json.loads(message)['response_channel'])
        releaser: threading.Thread = threading.Thread(target=self._release)
        releaser.start()
        releaser.join(_PARK_TIMEOUT)
        assert not releaser.is_alive()
        delivered: int = self._publish_ping(channel, message)
        assert self._answered.wait(_PARK_TIMEOUT)
        return delivered

    def reply(self, channel: str, message: str) -> int:
        """Publish for the holder and count who its reply reached."""
        delivered: int = self._publish_reply(channel, message)
        if channel in self._response_channels:
            self.receivers.append(delivered)
            self._answered.set()
        return delivered

    def reply_subscribers(self) -> int:
        """Count who is still subscribed to the response channel."""
        counts: list[tuple[str, int]] = typing.cast(
            'list[tuple[str, int]]',
            self._holder_connection.pubsub_numsub(*self._response_channels),
        )
        return sum(count for _channel, count in counts)


@pytest.mark.parametrize('operation', ['probe', 'acquire'])
def test_release_on_another_thread_keeps_a_probe_in_flight_listening(
    operation: str,
) -> None:
    """A probe keeps its reply subscription through a foreign ``release``.

    One lock object, two threads, as on 4.4.2: while the first thread
    is between the ping and the replies of ``probe`` or ``acquire``, a
    second thread releases the same lock object. The reply of the
    holder must still reach the subscription the first thread reads,
    so ``probe`` reports the holder and ``acquire`` finds the channel
    taken. What the first thread saw instead was a reply subscription
    disconnected under its read, which left the reply unread and, with
    a connection that fails a read on a closed socket, an exception of
    the connection layer out of ``probe`` or ``acquire``.
    """
    scene: _ReleaseAtThePing = _ReleaseAtThePing()
    scene.holder.acquire()
    outcome: object
    try:
        if operation == 'probe':
            outcome = [holder.holder_id for holder in scene.lock.probe()]
        else:
            outcome = scene.lock.acquire()
    except exceptions.LockException as error:
        outcome = error
    finally:
        scene.lock.release()
        scene.holder.release()

    assert scene.release_errors == []
    assert scene.receivers == [1]
    assert scene.reply_subscribers() == 0
    if operation == 'probe':
        assert outcome == [scene.holder.holder_id]
    else:
        assert isinstance(outcome, exceptions.AlreadyLocked)


# --- a holder_id kept in a slot ------------------------------------------


class _SlotHolderRedisLock(redis.RedisLock):
    """Keeps ``holder_id`` in a slot instead of the instance dictionary."""

    __slots__ = ('holder_id',)


class _SlotHolderWithoutStateRedisLock(_SlotHolderRedisLock):
    """Hands out its instance dictionary only, so the slot does not travel."""

    def __getstate__(self) -> dict[str, typing.Any]:
        return dict(vars(self))


@pytest.mark.parametrize('operation', [copy.copy, copy.deepcopy])
def test_copy_of_a_lock_with_its_holder_id_in_a_slot_is_its_own_holder(
    operation: typing.Callable[[redis.RedisLock], redis.RedisLock],
) -> None:
    """A twin gets its own ``holder_id`` wherever the class keeps it.

    The copy of an idle lock is an independent lock. A twin that kept
    the ``holder_id`` of the original in a slot answered for the
    original on the wire, and its probe read the reply of the original
    as a forged record of its own and stayed inconclusive.
    """
    decoding, _raw = _fake_server_pair()
    lock: _SlotHolderRedisLock = _SlotHolderRedisLock(
        str(random.random()),
        connection=decoding,
    )
    assert 'holder_id' not in vars(lock)

    twin: redis.RedisLock = operation(lock)

    assert type(twin) is _SlotHolderRedisLock
    assert 'holder_id' not in vars(twin)
    assert twin.holder_id != lock.holder_id
    lock.acquire()
    try:
        assert [holder.holder_id for holder in twin.probe()] == [
            lock.holder_id
        ]
    finally:
        twin.release()
        lock.release()


@pytest.mark.parametrize('operation', [copy.copy, copy.deepcopy])
def test_copy_leaves_a_slot_the_state_left_out_empty(
    operation: typing.Callable[[redis.RedisLock], redis.RedisLock],
) -> None:
    """A slot the state of a subclass does not carry is not filled in."""
    decoding, _raw = _fake_server_pair()
    lock: _SlotHolderWithoutStateRedisLock = _SlotHolderWithoutStateRedisLock(
        str(random.random()),
        connection=decoding,
    )

    twin: redis.RedisLock = operation(lock)

    assert type(twin) is _SlotHolderWithoutStateRedisLock
    assert not hasattr(twin, 'holder_id')


class _SlotHolderWithDefaultRedisLock(_SlotHolderWithoutStateRedisLock):
    """Answers for its empty ``holder_id`` slot with a default of its own."""

    def __getattr__(self, name: str) -> typing.Any:
        if name == 'holder_id':
            return 'default-of-the-class'
        raise AttributeError(name)


@pytest.mark.parametrize('operation', [copy.copy, copy.deepcopy])
def test_copy_leaves_an_empty_slot_empty_whatever_getattr_answers(
    operation: typing.Callable[[redis.RedisLock], redis.RedisLock],
) -> None:
    """A ``__getattr__`` default does not make an empty slot a filled one.

    The state of the class leaves the slot out, so the twin has nothing
    in it, as on 4.4.2, and reads the default of the class. A
    ``holder_id`` written into that slot replaced the default behind
    the back of the class.
    """
    decoding, _raw = _fake_server_pair()
    lock: _SlotHolderWithDefaultRedisLock = _SlotHolderWithDefaultRedisLock(
        str(random.random()),
        connection=decoding,
    )
    slot: typing.Any = vars(_SlotHolderRedisLock)['holder_id']
    assert slot.__get__(lock, type(lock)) == lock.holder_id

    twin: redis.RedisLock = operation(lock)

    assert type(twin) is _SlotHolderWithDefaultRedisLock
    with pytest.raises(AttributeError):
        slot.__get__(twin, type(twin))
    assert twin.holder_id == 'default-of-the-class'


# --- a later hold on a caller's client ------------------------------------

#: Seconds a deadline under test may take below: the self-check interval
#: and ``unavailable_timeout`` of the locks.
_REUSE_BUDGET: float = 0.5

#: Seconds a connection object takes to build during a later hold. Twice
#: the budget, so a connection built inside a deadline always uses that
#: deadline up, with no load on the machine and no race.
_REUSE_BUILD_DELAY: float = 1.0


class _Construction:
    """What a `_SlowToBuild` connection does when it is built."""

    def __init__(self) -> None:
        self.count: int = 0
        self.delay: float = 0.0


class _SlowToBuild:
    """Connection mixin that counts its constructions and can slow them.

    A pool hands ``construction`` to every connection it builds, and a
    pool the lock derives from the pool of the caller copies that
    keyword with the rest. The connections of the subscription and of
    the replies therefore report to the same object as the caller's.
    """

    def __init__(
        self,
        *args: typing.Any,
        construction: _Construction,
        **kwargs: typing.Any,
    ) -> None:
        construction.count += 1
        time.sleep(construction.delay)
        super().__init__(*args, **kwargs)


def _slow_to_build_client(construction: _Construction) -> client.Redis:
    """Return a client of a caller whose connections are `_SlowToBuild`."""
    pool: ConnectionPool = fakeredis.FakeStrictRedis(
        server=fakeredis.FakeServer(),
        decode_responses=True,
    ).connection_pool
    connection_class: typing.Any = type(
        '_SlowToBuildConnection',
        (_SlowToBuild, pool.connection_class),
        {},
    )
    kwargs: dict[str, typing.Any] = {
        **pool.connection_kwargs,
        'construction': construction,
    }
    return client.Redis(
        connection_pool=ConnectionPool(
            connection_class=connection_class,
            **kwargs,
        ),
    )


def _reuse_lock(
    connection: client.Redis,
    **kwargs: typing.Any,
) -> redis.RedisLock:
    """Return a lock on a new channel of the caller's ``connection``."""
    return redis.RedisLock(
        str(random.random()),
        connection=connection,
        thread_sleep_time=0.01,
        unavailable_timeout=_REUSE_BUDGET,
        interrupt_on_lost=False,
        **kwargs,
    )


def _leave_two_idle_connections(connection: client.Redis) -> None:
    """Leave the pool of the caller's ``connection`` two idle connections.

    Two are taken at the same moment and both go back, so a pool that
    had one connection object builds its second here. redis-py 5.0
    requires a command name for ``get_connection``. Since redis-py 5.3
    the argument is deprecated, and the ``DeprecationWarning`` it gives
    is one the warning filter of the suite ignores.
    """
    pool: typing.Any = connection.connection_pool
    taken: list[typing.Any] = [pool.get_connection('_') for _ in range(2)]
    for idle in taken:
        pool.release(idle)


@pytest.mark.parametrize(
    'same_lock',
    [False, True],
    ids=['new-lock', 'same-lock'],
)
def test_later_hold_builds_no_connection_inside_its_first_self_check(
    monkeypatch: pytest.MonkeyPatch,
    same_lock: bool,
) -> None:
    """The first self-check of a later hold passes on slow connections.

    An application keeps one client and uses it for one lock after
    another, a new `RedisLock` per hold or the same one acquired again.
    On 4.4.2 the replies were read on the pool of that client, which
    builds a connection object once and keeps it, so only the first
    hold on a client paid for one inside the deadline of its first
    self-check. A later hold that builds a client, a pool or a
    connection for its replies again pays that inside every first
    check, which loses a healthy lock as soon as the process is busy.
    Here every connection object built during the later hold takes
    twice as long as the check may take.
    """
    construction: _Construction = _Construction()
    connection: client.Redis = _slow_to_build_client(construction)
    lock: redis.RedisLock = _reuse_lock(
        connection,
        self_check_interval=_REUSE_BUDGET,
    )
    outcomes: list[str] = _shared._record_self_check_outcomes(
        monkeypatch,
        lock,
    )
    lock.acquire(timeout=0)
    try:
        assert _wait_for(lambda: bool(outcomes) or lock.lost)
        assert outcomes[:1] == ['passed']
    finally:
        lock.release()
    if same_lock:
        outcomes.clear()
    else:
        lock = _reuse_lock(connection, self_check_interval=_REUSE_BUDGET)
        outcomes = _shared._record_self_check_outcomes(monkeypatch, lock)

    construction.delay = _REUSE_BUILD_DELAY
    try:
        lock.acquire(timeout=0)
        try:
            assert _wait_for(lambda: bool(outcomes) or lock.lost)
            assert outcomes[:1] == ['passed']
            assert not lock.lost
        finally:
            lock.release()
    finally:
        construction.delay = 0.0


@pytest.mark.parametrize(
    'same_lock',
    [False, True],
    ids=['new-lock', 'same-lock'],
)
def test_later_hold_builds_no_connection_inside_its_fenced_confirm(
    same_lock: bool,
) -> None:
    """A fenced ``acquire(timeout=0)`` of a later hold wins a free channel.

    The confirm of a fenced grant waits `unavailable_timeout` for the
    echo of the lock, and 4.4.2 had no such wait. A later hold on the
    client of a caller therefore must not build a client, a pool or a
    connection for its replies inside that wait: when the building
    alone uses the wait up, no ping is published and the acquire of a
    free channel raises `AlreadyLocked`. Here every connection object
    built during the later hold takes twice as long as the wait.

    The pool of the caller gets a second idle connection before the
    later hold. The worker thread of the lock answers the ping of the
    confirm with a publish on the client of the caller, and it can ask
    that pool for a connection while the acquiring thread still has
    one out for the ping. A pool with one connection object then builds
    a second inside the wait, and the acquire fails for a connection of
    the caller's pool, which is not what this test is about.
    """
    construction: _Construction = _Construction()
    connection: client.Redis = _slow_to_build_client(construction)
    lock: redis.RedisLock = _reuse_lock(connection, fencing=True)
    lock.acquire(timeout=0)
    lock.release()
    if not same_lock:
        lock = _reuse_lock(connection, fencing=True)
    _leave_two_idle_connections(connection)

    construction.delay = _REUSE_BUILD_DELAY
    try:
        lock.acquire(timeout=0)
        try:
            assert lock.fence_token is not None
            lock.ensure_held()
        finally:
            lock.release()
    finally:
        construction.delay = 0.0


# --- the reply pool the locks on one caller's pool share -------------------


class _RecordingPool(ConnectionPool):
    """A pool that records every ``disconnect`` it is asked for."""

    def __init__(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        self.disconnect_calls: list[bool] = []
        super().__init__(*args, **kwargs)

    def disconnect(self, inuse_connections: bool = True) -> None:
        self.disconnect_calls.append(inuse_connections)
        super().disconnect(inuse_connections)


class _RecordingBlockingPool(BlockingConnectionPool):
    """A blocking pool that records every ``disconnect`` it is asked for.

    The call is handed on with the arguments it came with and no
    others, because ``BlockingConnectionPool.disconnect`` takes none on
    redis-py 5.0.
    """

    def __init__(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        self.disconnect_calls: list[bool] = []
        super().__init__(*args, **kwargs)  # type: ignore[no-untyped-call]

    def disconnect(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        self.disconnect_calls.append(
            args[0] if args else kwargs.get('inuse_connections', True)
        )
        super().disconnect(*args, **kwargs)


class _OldSignaturePool(_RecordingBlockingPool):
    """A pool whose ``disconnect`` takes no argument.

    That is ``BlockingConnectionPool`` on redis-py 5.0, where the call
    disconnects the connections in use as well.
    """

    def disconnect(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        if args or kwargs:
            raise TypeError('disconnect() takes 1 positional argument')
        super().disconnect()


def _caller_client(
    pool_class: type[ConnectionPool] = _RecordingPool,
    client_class: type[client.Redis] = client.Redis,
    **pool_kwargs: typing.Any,
) -> client.Redis:
    """Return a caller's client on a new fake server and its own pool."""
    pool: ConnectionPool = fakeredis.FakeStrictRedis(
        server=fakeredis.FakeServer(),
        decode_responses=True,
    ).connection_pool
    return client_class(
        connection_pool=pool_class(
            connection_class=pool.connection_class,
            **{**pool.connection_kwargs, **pool_kwargs},
        ),
    )


def _another_client(connection: client.Redis) -> client.Redis:
    """Return a client of somebody else on the server of ``connection``."""
    kwargs: typing.Any = connection.get_connection_kwargs()
    return fakeredis.FakeStrictRedis(
        server=kwargs['server'],
        decode_responses=True,
    )


def _reply_pool(lock: redis.RedisLock, connection: client.Redis) -> typing.Any:
    """Return the pool ``lock`` reads its replies on, deriving it if new."""
    return lock._get_response_client(connection).connection_pool


def _shared_entry(
    connection: client.Redis,
) -> redis._SharedResponsePool | None:
    """Return the entry the module keeps for the caller's pool, if any."""
    entry: redis._SharedResponsePool | None = redis._response_pools.get(
        id(connection.connection_pool)
    )
    if entry is None or entry.owner() is not connection.connection_pool:
        return None
    return entry


def _shared_reply_pool(connection: client.Redis) -> typing.Any:
    """Return the reply pool the module keeps for the caller's pool."""
    entry: redis._SharedResponsePool | None = _shared_entry(connection)
    assert entry is not None
    return entry.pool


def test_locks_on_one_callers_pool_share_a_reply_pool_not_a_client() -> None:
    """One reply pool per caller's pool, one response client per lock.

    The connection objects live in the pool, so that is what the locks
    share and what outlives a ``release``. The client on top of it
    stays the lock's own and goes at its ``release``, as before.
    """
    connection: client.Redis = _caller_client()
    first: redis.RedisLock = _reuse_lock(connection)
    second: redis.RedisLock = _reuse_lock(connection)

    first_client: client.Redis = first._get_response_client(connection)
    second_client: client.Redis = second._get_response_client(connection)

    assert first_client is not second_client
    assert first_client.connection_pool is second_client.connection_pool
    assert first_client.connection_pool is not connection.connection_pool
    assert _shared_reply_pool(connection) is first_client.connection_pool
    shared: typing.Any = _shared_reply_pool(connection)
    first.release()
    second.release()
    assert redis._registered_response_client(first) is None
    assert redis._registered_response_client(second) is None
    assert _shared_reply_pool(connection) is shared
    assert _reply_pool(_reuse_lock(connection), connection) is shared
    assert shared.disconnect_calls == []


def test_lock_with_its_own_connection_has_a_reply_pool_of_its_own() -> None:
    """A lock that built its connection shares nothing and leaves nothing."""
    lock: redis.RedisLock = redis.RedisLock(str(random.random()))
    other: redis.RedisLock = redis.RedisLock(str(random.random()))
    connection: client.Redis = lock.get_connection()

    pool: typing.Any = _reply_pool(lock, connection)

    assert pool is not connection.connection_pool
    assert _reply_pool(other, connection) is not pool
    assert _shared_entry(connection) is None
    lock.release()
    other.release()


#: The collections `_collect_until` asks for at most. CPython frees a
#: reference cycle in the collection that finds it, and three is what
#: these tests always allowed there. PyPy keeps an object with a
#: finaliser through the collection that finds it unreachable, together
#: with everything it refers to, and runs a weak reference callback some
#: time after the collection that cleared the reference. A caller's
#: client, its pool, the entry and the reply pool therefore go a few
#: collections apart there. The reply pool went last, after four to
#: nine collections where that was measured, and not after the same
#: number in every run.
_COLLECTIONS: int = 3 if platform.python_implementation() == 'CPython' else 50


def _collect_until(gone: typing.Callable[[], bool]) -> int:
    """Collect until ``gone`` holds and return the collections that took.

    Stops after `_COLLECTIONS` whatever ``gone`` says, so the caller
    still asserts what it expects to be gone.
    """
    number: int = 0
    while number < _COLLECTIONS:
        gc.collect()
        number += 1
        if gone():
            break
    return number


@contextlib.contextmanager
def _threads_start_untraced() -> typing.Generator[None, None, None]:
    """Start the threads of the block without the run's trace function.

    The pure Python tracer of coverage keeps the thread object of every
    thread it traced until the run ends. It is the tracer that measures
    on PyPy, and the one ``COVERAGE_CORE=pytrace`` asks for on CPython.
    A worker thread refers to its lock and the lock to the caller's
    client, so a test that waits for a client to be collected after a
    hold would wait for the end of the run under that tracer. What a
    worker thread runs is measured by the other tests.
    """
    hook: typing.Any = threading.gettrace()
    threading.settrace(typing.cast('typing.Any', None))
    try:
        yield
    finally:
        threading.settrace(hook)


def _bare_pool_client(
    pool_class: type[ConnectionPool],
    client_class: type[client.Redis] = client.Redis,
    **pool_kwargs: typing.Any,
) -> client.Redis:
    """Return a client on a pool of ``pool_class`` that never connects.

    The connection class is the one of redis-py, and nothing listens on
    port 1.
    """
    return client_class(connection_pool=pool_class(port=1, **pool_kwargs))


def _fake_caller_client() -> client.Redis:
    """Return a client as a caller of fakeredis builds it."""
    return fakeredis.FakeStrictRedis(
        server=fakeredis.FakeServer(),
        decode_responses=True,
    )


@pytest.mark.parametrize(
    ('build', 'hold'),
    [
        (lambda: _bare_pool_client(ConnectionPool), False),
        (lambda: _bare_pool_client(BlockingConnectionPool), False),
        # Never connected: nothing listens on port 1.
        (lambda: client.Redis(port=1), False),
        (_fake_caller_client, True),
        (_caller_client, True),
    ],
    ids=['pool', 'blocking-pool', 'plain-client', 'fakeredis', 'own-pool'],
)
def test_reply_pool_goes_when_the_callers_pool_is_collected(
    build: typing.Callable[[], client.Redis],
    hold: bool,
) -> None:
    """The module keeps no caller's pool or client of these five alive.

    The entry of a caller's pool keeps the reply pool and the
    connection arguments it was derived from. With the arguments
    redis-py and fakeredis give a client by themselves, which is what
    the five have, neither reaches back to the caller's pool or client,
    and the entry goes with the pool. A connection argument that does
    reach back keeps the entry and both pools for the life of the
    process. No case here has one.
    """
    connection: client.Redis = build()
    lock: redis.RedisLock = _reuse_lock(connection)
    with _threads_start_untraced():
        if hold:
            lock.acquire(timeout=0)
            lock.probe()
        caller: weakref.ReferenceType[client.Redis] = weakref.ref(connection)
        caller_pool: weakref.ReferenceType[ConnectionPool] = weakref.ref(
            connection.connection_pool
        )
        reply_pool: weakref.ReferenceType[typing.Any] = weakref.ref(
            _reply_pool(lock, connection)
        )
        assert _shared_entry(connection) is not None
        key: int = id(connection.connection_pool)
        lock.release()
    assert reply_pool() is not None

    del lock, connection
    # A pool of redis-py sits in a reference cycle, so only the cyclic
    # collector frees it. The reply pool is the last to go: the entry
    # holds it until the weak reference callback has run.
    _collect_until(
        lambda: reply_pool() is None and key not in redis._response_pools
    )

    assert caller() is None
    assert caller_pool() is None
    assert reply_pool() is None
    assert key not in redis._response_pools


class _BrokenEquality(_Construction):
    """A value in the connection arguments that cannot be compared."""

    def __init__(self, raises: bool) -> None:
        super().__init__()
        self.raises: bool = raises

    def __eq__(self, other: object) -> bool:
        if self.raises:
            raise RuntimeError('compared')
        return False


@pytest.mark.parametrize(
    'raises',
    [False, True],
    ids=['unequal-to-itself', 'raises'],
)
def test_reply_pool_is_reused_whatever_a_value_says_of_itself(
    raises: bool,
) -> None:
    """The connection arguments are compared by identity, never by value."""
    construction: _BrokenEquality = _BrokenEquality(raises)
    if raises:
        with pytest.raises(RuntimeError, match='compared'):
            assert construction != construction
    else:
        assert construction != construction
    connection: client.Redis = _slow_to_build_client(construction)
    pools: list[typing.Any] = []
    for _ in range(3):
        lock: redis.RedisLock = _reuse_lock(connection)
        pools.append(_reply_pool(lock, connection))
        lock.release()

    assert pools[1] is pools[0]
    assert pools[2] is pools[0]
    assert _shared_reply_pool(connection) is pools[0]


class _Encoding(str):
    """The name of an encoding that is an object of its own.

    Two instances of one value are equal and still two objects on every
    interpreter. Two ``str`` of one value are not: on PyPy ``is``
    compares an exact ``str``, ``int`` or ``float`` by value.
    """

    __slots__ = ()


class _FreshKwargsRedis(client.Redis):
    """A client whose connection arguments are new objects at every call.

    The encoding is replaced by an equal one that is another object.
    """

    def _fresh_encoding(self) -> str:
        return _Encoding('utf-8')

    def get_connection_kwargs(self) -> dict[str, typing.Any]:
        kwargs: dict[str, typing.Any] = dict(super().get_connection_kwargs())
        kwargs['encoding'] = self._fresh_encoding()
        return kwargs


class _RebuiltStrKwargsRedis(_FreshKwargsRedis):
    """A client whose encoding is an equal ``str`` built again every call."""

    def _fresh_encoding(self) -> str:
        return str(b'utf-8', 'ascii')


#: Numbers the encodings `_OtherValueKwargsRedis` hands out.
_OTHER_VALUES: typing.Iterator[int] = itertools.count()


class _OtherValueKwargsRedis(_FreshKwargsRedis):
    """A client whose encoding has another value at every call.

    No such encoding exists. Nothing connects with it.
    """

    def _fresh_encoding(self) -> str:
        return f'spam-{next(_OTHER_VALUES)}'


#: Whether a ``str`` built a second time is another object. It is on
#: CPython. On PyPy ``is`` compares an exact ``str`` by value, so there
#: an argument replaced by an equal ``str`` is replaced by nothing a
#: program can tell from the one before.
_REBUILT_STR_IS_ANOTHER_OBJECT: bool = str(b'utf-8', 'ascii') is not str(
    b'utf-8', 'ascii'
)


@pytest.mark.parametrize(
    ('client_class', 'values', 'replaced'),
    [
        (_OtherValueKwargsRedis, 3, True),
        (_FreshKwargsRedis, 1, True),
        (_RebuiltStrKwargsRedis, 1, _REBUILT_STR_IS_ANOTHER_OBJECT),
    ],
    ids=['other-value', 'equal-object', 'equal-str'],
)
def test_reply_pool_is_replaced_when_an_argument_is_another_object(
    client_class: type[client.Redis],
    values: int,
    replaced: bool,
) -> None:
    """The reply pool is replaced exactly when an argument is another object.

    Another value is another object on every interpreter, and so is an
    equal instance of a class of the caller's. An equal ``str`` built
    again is another object on CPython and replaces the pool there. On
    PyPy ``is`` calls the two the same, and the pool derived from the
    earlier one is kept. That pool was given a value that nothing tells
    from the new one, so it connects the same way.
    """
    connection: client.Redis = _bare_pool_client(ConnectionPool, client_class)
    pools: list[typing.Any] = []
    for _ in range(3):
        lock: redis.RedisLock = _reuse_lock(connection)
        response_client: client.Redis = lock._get_response_client(connection)
        assert response_client is not connection
        pools.append(response_client.connection_pool)
        lock.release()

    assert len({id(pool) for pool in pools}) == (3 if replaced else 1)
    encodings: list[str] = [
        pool.connection_kwargs['encoding'] for pool in pools
    ]
    assert len(set(encodings)) == values
    assert values == 3 or set(encodings) == {'utf-8'}
    assert _shared_reply_pool(connection) is pools[2]


@pytest.mark.parametrize(
    'pool_class',
    [_RecordingPool, _RecordingBlockingPool, _OldSignaturePool],
)
def test_changed_arguments_replace_the_reply_pool_and_leave_it_alone(
    pool_class: type[ConnectionPool],
) -> None:
    """One entry per caller's pool, however often its arguments change.

    A reply pool derived from other arguments than the caller's pool
    has now would connect with the old ones. It is replaced and the
    table does not grow. No ``disconnect`` is asked of the replaced
    pool: on a ``BlockingConnectionPool`` of redis-py 5.0 that call
    takes the connections in use as well, and takes no argument to say
    otherwise. The lock never reads its replies on the caller's command
    connection because of it. What the replaced pool leaves behind is a
    reply subscription that keeps reading on its connection, and idle
    connections that have no socket.
    """
    connection: client.Redis = _caller_client(
        pool_class,
        client_class=_FreshKwargsRedis,
    )
    first: redis.RedisLock = _reuse_lock(connection)
    first_client: client.Redis = first._get_response_client(connection)
    assert first_client is not connection
    channel: str = str(random.random())
    reading: client.PubSub = first._get_pubsub(first_client)
    reading.subscribe(channel)
    finished: client.PubSub = first._get_pubsub(first_client)
    finished.subscribe(str(random.random()))
    idle: typing.Any = finished.connection
    finished.close()
    pools: list[typing.Any] = [first_client.connection_pool]
    sizes: list[int] = [len(redis._response_pools)]
    for _ in range(2):
        lock: redis.RedisLock = _reuse_lock(connection)
        response_client: client.Redis = lock._get_response_client(connection)
        assert response_client is not connection
        pools.append(response_client.connection_pool)
        sizes.append(len(redis._response_pools))
        lock.release()

    assert len({id(pool) for pool in pools}) == 3
    assert [pool.disconnect_calls for pool in pools] == [[], [], []]
    assert _shared_reply_pool(connection) is pools[2]
    # Other tests' pools may be collected meanwhile, so never larger.
    assert sizes[2] <= sizes[0]
    assert idle._sock is None
    received: list[typing.Any] = []

    def spam_arrived() -> bool:
        message: typing.Any = reading.get_message(timeout=0.1)
        if message is not None and message['type'] == 'message':
            received.append(message['data'])
        return bool(received)

    try:
        assert _another_client(connection).publish(channel, 'spam') == 1
        assert _wait_for(spam_arrived)
        assert received == ['spam']
    finally:
        reading.close()
        first.release()


@pytest.mark.parametrize(
    'pool_class',
    [ConnectionPool, BlockingConnectionPool],
)
def test_changed_arguments_replace_the_reply_pool_of_a_redis_py_pool(
    pool_class: type[ConnectionPool],
) -> None:
    """The pool classes of redis-py itself are replaced the same way.

    Nothing connects here. Replacing the entry raises nothing on any
    supported redis-py, so the lock never reads its replies on the
    caller's command connection because of it.
    """
    connection: client.Redis = _bare_pool_client(pool_class, _FreshKwargsRedis)
    pools: list[typing.Any] = []
    for _ in range(3):
        lock: redis.RedisLock = _reuse_lock(connection)
        response_client: client.Redis = lock._get_response_client(connection)
        assert response_client is not connection
        pools.append(response_client.connection_pool)
        lock.release()

    assert len({id(pool) for pool in pools}) == 3
    assert {type(pool) for pool in pools} == {pool_class}
    assert _shared_reply_pool(connection) is pools[2]


class _ValueEqualPool(_RecordingPool):
    """A pool that equals every other pool of its class."""

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _ValueEqualPool)

    def __hash__(self) -> int:
        return 1


class _UnhashablePool(_RecordingPool):
    """A pool that defines equality and with it loses its hash."""

    def __eq__(self, other: object) -> bool:
        return self is other


class _NeverComparedPool(_RecordingPool):
    """A pool that can be neither hashed nor compared."""

    def __eq__(self, other: object) -> bool:
        raise RuntimeError('compared')

    def __hash__(self) -> int:
        raise RuntimeError('hashed')


@pytest.mark.parametrize(
    'pool_class',
    [_ValueEqualPool, _UnhashablePool, _NeverComparedPool],
)
def test_reply_pool_is_found_by_the_identity_of_the_callers_pool(
    pool_class: type[ConnectionPool],
) -> None:
    """No ``__hash__`` or ``__eq__`` of a caller's pool class is called.

    An entry counts for the very pool it was derived from and for no
    other, whatever the pool says of itself: equal to every pool of its
    class, without a hash, or raising from both.
    """
    callers: list[client.Redis] = [
        _caller_client(pool_class),
        _caller_client(pool_class),
    ]
    locks: list[redis.RedisLock] = [
        _reuse_lock(connection) for connection in callers * 2
    ]

    pools: list[typing.Any] = [
        _reply_pool(lock, connection)
        for lock, connection in zip(locks, callers * 2, strict=True)
    ]

    assert pools[0] is not pools[1]
    assert pools[2:] == pools[:2]
    assert pools[0] is not callers[0].connection_pool
    assert _shared_reply_pool(callers[0]) is pools[0]
    assert _shared_reply_pool(callers[1]) is pools[1]
    assert [pool.disconnect_calls for pool in pools] == [[]] * 4
    for lock in locks:
        lock.release()


def test_entry_under_a_reused_identity_is_not_taken_for_this_pool() -> None:
    """An entry counts only while its weak reference names this pool.

    The two pools have the very same connection arguments and classes,
    so only the weak reference tells the entry of one from the other.
    """
    first: client.Redis = _caller_client()
    first_pool: ConnectionPool = first.connection_pool
    second: client.Redis = client.Redis(
        connection_pool=_RecordingPool(
            connection_class=first_pool.connection_class,
            **first_pool.connection_kwargs,
        ),
    )
    first_lock: redis.RedisLock = _reuse_lock(first)
    second_lock: redis.RedisLock = _reuse_lock(second)
    first_reply: typing.Any = _reply_pool(first_lock, first)
    # As if the second pool had been built at the address of the first.
    redis._response_pools[id(second.connection_pool)] = redis._response_pools[
        id(first_pool)
    ]

    second_reply: typing.Any = _reply_pool(second_lock, second)

    assert second_reply is not first_reply
    assert _shared_reply_pool(second) is second_reply
    assert _shared_reply_pool(first) is first_reply
    first_lock.release()
    second_lock.release()


def test_pool_without_weak_references_is_not_kept() -> None:
    """Nothing is stored for a pool whose end nothing could notice."""
    owner: typing.Any = object()
    with pytest.raises(TypeError):
        weakref.ref(owner)
    derived: list[ConnectionPool] = []

    def derive() -> ConnectionPool:
        derived.append(ConnectionPool())
        return derived[-1]

    assert redis._shared_response_pool(owner, {}, derive) is None
    assert derived == []
    assert id(owner) not in redis._response_pools


def test_callers_pool_that_is_not_kept_gets_a_reply_pool_per_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller's pool the table cannot keep still gets the reply client.

    The replies must not fall back to the caller's command connection
    for it: the pool can be cloned, only its end cannot be noticed.
    """
    monkeypatch.setattr(redis, '_shared_response_pool', lambda *args: None)
    connection: client.Redis = _caller_client()
    lock: redis.RedisLock = _reuse_lock(connection)
    other: redis.RedisLock = _reuse_lock(connection)

    response_client: client.Redis = lock._get_response_client(connection)

    assert response_client is not connection
    kwargs: typing.Any = response_client.get_connection_kwargs()
    assert kwargs.get('encoding_errors') == 'replace'
    assert kwargs.get('decode_responses') is True
    assert _reply_pool(other, connection) is not (
        response_client.connection_pool
    )
    assert _shared_entry(connection) is None
    lock.release()
    other.release()


def test_two_derivations_at_the_same_moment_each_keep_their_pool() -> None:
    """The table has no lock, so two threads may derive for one pool.

    Each then reads on the pool it derived, the one stored last serves
    the locks after them, and nothing is disconnected under the other.
    """
    connection: client.Redis = _caller_client()
    owner: ConnectionPool = connection.connection_pool
    kwargs: dict[str, typing.Any] = {}
    derived: list[_RecordingPool] = []

    def derive() -> ConnectionPool:
        derived.append(_RecordingPool(connection_class=owner.connection_class))
        return derived[-1]

    def racing() -> ConnectionPool:
        # Another thread derives and stores in the middle of this one.
        assert (
            redis._shared_response_pool(owner, kwargs, derive) is (derived[0])
        )
        return derive()

    assert redis._shared_response_pool(owner, kwargs, racing) is derived[1]
    assert _shared_reply_pool(connection) is derived[1]
    assert redis._shared_response_pool(owner, kwargs, derive) is derived[1]
    assert [pool.disconnect_calls for pool in derived] == [[], []]


def test_late_callback_of_an_older_entry_leaves_the_newer_entry() -> None:
    """Only the dead reference of the stored entry removes that entry."""
    connection: client.Redis = _caller_client()
    lock: redis.RedisLock = _reuse_lock(connection)
    pool: typing.Any = _reply_pool(lock, connection)
    key: int = id(connection.connection_pool)
    older: weakref.ReferenceType[ConnectionPool] = weakref.ref(
        connection.connection_pool,
        lambda _reference: None,
    )

    redis._forget_response_pool(key, older)

    assert _shared_reply_pool(connection) is pool
    entry: redis._SharedResponsePool | None = _shared_entry(connection)
    assert entry is not None
    redis._forget_response_pool(key, entry.owner)
    assert _shared_entry(connection) is None
    redis._forget_response_pool(key, entry.owner)
    lock.release()


def test_response_client_race_leaves_the_shared_reply_pool_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The thread that loses the race for the client disconnects nothing."""
    connection: client.Redis = _caller_client()
    lock: redis.RedisLock = _reuse_lock(connection)
    winner: client.Redis = _another_client(connection)
    original: typing.Callable[..., typing.Any] = redis._shared_response_pool

    def racing(*args: typing.Any) -> typing.Any:
        pool: typing.Any = original(*args)
        # The other thread registers its client while this one derives.
        redis._register_response_client(lock, winner)
        return pool

    monkeypatch.setattr(redis, '_shared_response_pool', racing)

    assert lock._get_response_client(connection) is winner
    assert _shared_reply_pool(connection).disconnect_calls == []
    lock.release()


class _ReleaseAnotherLockAtThePing(_ReleaseAtThePing):
    """Releases another lock on the same connection at the first ping.

    The other lock has probed before, so it has a response client on
    the reply pool the lock under test reads on.
    """

    def __init__(self) -> None:
        super().__init__()
        connection: client.Redis = self.lock.get_connection()
        self.other: redis.RedisLock = _reuse_lock(connection)
        self.reply_pool: typing.Any = _reply_pool(self.other, connection)
        self.disconnects: list[tuple[typing.Any, ...]] = []
        setattr(  # noqa: B010
            self.reply_pool,
            'disconnect',
            lambda *args, **kwargs: self.disconnects.append((args, kwargs)),
        )

    def _release(self) -> None:
        self.other.release()


@pytest.mark.parametrize('operation', ['probe', 'acquire'])
def test_release_of_another_lock_keeps_a_probe_in_flight_listening(
    operation: str,
) -> None:
    """A probe keeps its reply subscription through another lock's release.

    Two locks on one caller's connection share a reply pool. While the
    first is between the ping and the replies of ``probe`` or
    ``acquire``, the second is released. The reply of the holder must
    still reach the subscription the first reads, and nothing may
    disconnect the pool they share.
    """
    scene: _ReleaseAnotherLockAtThePing = _ReleaseAnotherLockAtThePing()
    assert _reply_pool(scene.lock, scene.lock.get_connection()) is (
        scene.reply_pool
    )
    scene.holder.acquire()
    outcome: object
    try:
        if operation == 'probe':
            outcome = [holder.holder_id for holder in scene.lock.probe()]
        else:
            outcome = scene.lock.acquire()
    except exceptions.LockException as error:
        outcome = error
    finally:
        scene.lock.release()
        scene.holder.release()

    assert redis._registered_response_client(scene.other) is None
    assert scene.disconnects == []
    assert scene.receivers == [1]
    assert scene.reply_subscribers() == 0
    if operation == 'probe':
        assert outcome == [scene.holder.holder_id]
    else:
        assert isinstance(outcome, exceptions.AlreadyLocked)


def test_hostile_frames_do_not_spoil_the_connection_for_the_next_lock() -> (
    None
):
    """A reply connection that read hostile frames serves the next lock.

    The locks on one caller's connection take their reply connections
    from one pool, so the connection object one lock read an undecodable
    frame and a frame over the frame bound on is the one the next lock
    draws. The next lock must probe conclusively on it. Every reply
    subscription disconnects its connection when it closes, so nothing
    of the frames is left in it.
    """
    construction: _Construction = _Construction()
    connection: client.Redis = _slow_to_build_client(construction)
    raw: client.Redis = fakeredis.FakeStrictRedis(
        server=typing.cast('typing.Any', connection.get_connection_kwargs())[
            'server'
        ],
    )
    channel: str = str(random.random())
    holder: redis.RedisLock = redis.RedisLock(
        channel,
        connection=_another_client(connection),
        thread_sleep_time=0.01,
    )
    first: redis.RedisLock = redis.RedisLock(
        channel,
        connection=connection,
        thread_sleep_time=0.01,
        unavailable_timeout=_REUSE_BUDGET,
    )
    second: redis.RedisLock = redis.RedisLock(
        channel,
        connection=connection,
        thread_sleep_time=0.01,
        unavailable_timeout=_REUSE_BUDGET,
    )
    delivered: list[int] = []
    publish: typing.Callable[..., int] = connection.publish

    def hostile(target: str, message: str) -> int:
        """Put the hostile frames on the reply channel ahead of the ping."""
        response_channel: str = json.loads(message)['response_channel']
        delivered.append(raw.publish(response_channel, b'\xff\xfe\xfd'))
        delivered.append(
            raw.publish(
                response_channel,
                'x' * (first._max_frame_chars() + 1),
            )
        )
        return publish(target, message)

    holder.acquire()
    try:
        setattr(connection, 'publish', hostile)  # noqa: B010
        try:
            # What this probe makes of the two frames is not the point
            # here, and it differs between redis-py releases.
            first.probe()
        finally:
            setattr(connection, 'publish', publish)  # noqa: B010
            first.release()
        # One receiver each: the reply subscription of the first probe,
        # which had both frames ahead of the reply of the holder.
        assert delivered == [1, 1]
        built: int = construction.count

        holders: list[redis.RedisLockHolder] = second.probe()

        assert [found.holder_id for found in holders] == [holder.holder_id]
        # No connection object was built for it: the second probe read
        # on the one the first probe left in the pool.
        assert construction.count == built
    finally:
        second.release()
        holder.release()


@pytest.mark.skipif(os.name == 'nt', reason='os.fork is POSIX-only')
def test_forked_child_derives_its_own_reply_connections() -> None:
    """A forked child reads its replies on connections of its own.

    The parent has one reply subscription open and one reply connection
    idle in the pool, and another thread is in the middle of a
    derivation for another pool at the fork. The table has no lock the
    child could inherit locked, so the child must get through, and the
    connection it reads on must be neither of the two its parent built.
    """
    connection: client.Redis = _caller_client()
    lock: redis.RedisLock = _reuse_lock(connection)
    response_client: client.Redis = lock._get_response_client(connection)
    in_flight: client.PubSub = lock._get_pubsub(response_client)
    in_flight.subscribe(str(random.random()))
    finished: client.PubSub = lock._get_pubsub(response_client)
    finished.subscribe(str(random.random()))
    parents: list[typing.Any] = [in_flight.connection, finished.connection]
    finished.close()
    reply_pool: typing.Any = response_client.connection_pool
    assert parents[0] is not parents[1]
    assert reply_pool._available_connections == [parents[1]]
    other: client.Redis = _caller_client()
    released: threading.Event = threading.Event()
    inside: threading.Event = threading.Event()

    def parked() -> ConnectionPool:
        inside.set()
        released.wait(_PARK_TIMEOUT)
        return ConnectionPool()

    deriving: threading.Thread = threading.Thread(
        target=redis._shared_response_pool,
        args=(other.connection_pool, {}, parked),
    )
    deriving.start()
    try:
        assert inside.wait(_PARK_TIMEOUT)
        pid: int = os.fork()
        if pid == 0:  # pragma: no cover - child process, exits via os._exit
            # A child that hangs dies of the alarm.
            signal.alarm(int(_PARK_TIMEOUT))
            status: int = 1
            try:
                child: redis.RedisLock = _reuse_lock(connection)
                mine: client.PubSub = child._get_pubsub(
                    child._get_response_client(connection)
                )
                mine.subscribe(str(random.random()))
                inherited: bool = any(
                    mine.connection is parent for parent in parents
                )
                status = 3 if inherited else 0
                if mine.connection_pool is not reply_pool:
                    status = 4
            finally:
                os._exit(status)
        _waited, wait_status = os.waitpid(pid, 0)
    finally:
        released.set()
        deriving.join(_PARK_TIMEOUT)
        in_flight.close()
        lock.release()

    assert os.waitstatus_to_exitcode(wait_status) == 0


def test_callers_pool_is_collected_while_another_thread_derives() -> None:
    """The entry of a collected pool goes while a derivation is under way.

    The entry is removed by a weak reference callback, which runs on
    whatever thread the collector happens to run on. The table has no
    lock that callback could wait for, so the entry is gone while the
    derivation is still parked. A callback that waited for a lock the
    derivation holds would let the collection return only once the
    derivation had given up waiting for this test.
    """
    connection: client.Redis = _caller_client()
    lock: redis.RedisLock = _reuse_lock(connection)
    reply_pool: weakref.ReferenceType[typing.Any] = weakref.ref(
        _reply_pool(lock, connection)
    )
    key: int = id(connection.connection_pool)
    lock.release()
    other: client.Redis = _caller_client()
    released: threading.Event = threading.Event()
    inside: threading.Event = threading.Event()
    let_go_by_the_test: list[bool] = []

    def parked() -> ConnectionPool:
        inside.set()
        let_go_by_the_test.append(released.wait(_PARK_TIMEOUT))
        return ConnectionPool()

    deriving: threading.Thread = threading.Thread(
        target=redis._shared_response_pool,
        args=(other.connection_pool, {}, parked),
    )
    deriving.start()
    try:
        assert inside.wait(_PARK_TIMEOUT)
        del lock, connection
        _collect_until(
            lambda: reply_pool() is None and key not in redis._response_pools
        )
        assert reply_pool() is None
        assert key not in redis._response_pools
    finally:
        released.set()
        deriving.join(_PARK_TIMEOUT)

    assert let_go_by_the_test == [True]


def test_two_locks_on_a_small_callers_pool_check_and_probe_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller's pool of two connections serves two locks at once.

    On 4.4.2 a reply subscription took a connection of the caller's
    pool, so two locks that checked or probed at the same moment needed
    four and a pool this small failed them. The reply pool of a pool
    that raises at its limit has the limit of the library, however
    small the caller's pool is, and sharing it between the locks must
    not give it a smaller one: each lock then needs one connection of
    the caller's pool at a time, for its commands.
    """
    connection: client.Redis = _caller_client(max_connections=2)
    # The interval is the budget of a check, and the first check of
    # each lock builds a connection object inside it.
    held: list[redis.RedisLock] = [
        _reuse_lock(connection, self_check_interval=_REUSE_BUDGET)
        for _ in range(2)
    ]
    outcomes: list[list[str]] = [
        _shared._record_self_check_outcomes(monkeypatch, lock) for lock in held
    ]
    for lock in held:
        lock.acquire(timeout=0)
    try:
        assert _wait_for(
            lambda: (
                all(len(passed) >= 2 for passed in outcomes)
                or any(lock.lost for lock in held)
            )
        )
        assert [passed[:2] for passed in outcomes] == [['passed'] * 2] * 2
    finally:
        for lock in held:
            lock.release()

    channel: str = str(random.random())
    holder: redis.RedisLock = redis.RedisLock(
        channel,
        connection=_another_client(connection),
        thread_sleep_time=0.01,
    )
    probers: list[redis.RedisLock] = [
        redis.RedisLock(
            channel,
            connection=connection,
            thread_sleep_time=0.01,
            unavailable_timeout=_REUSE_BUDGET,
        )
        for _ in range(2)
    ]
    seen: list[object] = []

    def probe(prober: redis.RedisLock, barrier: threading.Barrier) -> None:
        barrier.wait(_PARK_TIMEOUT)
        try:
            seen.append([found.holder_id for found in prober.probe()])
        except Exception as error:  # pragma: no cover - reported below
            seen.append(error)

    holder.acquire()
    try:
        for _ in range(5):
            together: threading.Barrier = threading.Barrier(2)
            threads: list[threading.Thread] = [
                threading.Thread(target=probe, args=(prober, together))
                for prober in probers
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(_PARK_TIMEOUT)
    finally:
        for prober in probers:
            prober.release()
        holder.release()

    assert seen == [[holder.holder_id]] * 10


# --- the limits of the reply pool of a caller's pool -----------------------

#: The limit of `_SmallPool` and `_SmallBlockingPool` for a caller that
#: names none. Three reply waits at the same moment pass it.
_SMALL_LIMIT: int = 2

#: The limit the library gives the reply pool of a pool that raises at
#: its limit. The number is written out here and not read from the
#: library, so that a test fails when it changes.
_PLAIN_REPLY_LIMIT: int = 2**16


class _SmallPool(_RecordingPool):
    """A pool class whose own limit a test can reach.

    A reply pool is of the class of the caller's pool, so a reply pool
    built from the connection arguments alone has the limit of that
    class. The limit of the pool classes of redis-py differs between
    its releases and is out of reach of a test in some of them. This
    class stands in with a limit that three waits pass.
    """

    def __init__(
        self,
        connection_class: typing.Any,
        max_connections: int | None = None,
        **connection_kwargs: typing.Any,
    ) -> None:
        super().__init__(
            connection_class=connection_class,
            max_connections=max_connections or _SMALL_LIMIT,
            **connection_kwargs,
        )


class _SmallBlockingPool(_RecordingBlockingPool):
    """As `_SmallPool`, for a pool that waits when it has no connection.

    The wait of the class is longer than any wait of a test, so a reply
    pool that has it instead of the caller's shows as a blocked thread.
    """

    def __init__(
        self,
        max_connections: int | None = None,
        timeout: float | None = _PARK_TIMEOUT * 2,
        **kwargs: typing.Any,
    ) -> None:
        super().__init__(
            max_connections=max_connections or _SMALL_LIMIT,
            timeout=timeout,
            **kwargs,
        )


class _ReplyWaits:
    """Parks every other thread right after it opens a reply subscription.

    A parked thread has taken its connection from the reply pool, so
    the number of threads parked is the number of reply waits that are
    open at the same moment. The thread of the test is never parked.

    The threads are let go one at a time or all together. One at a
    time, no two of them send a command over the caller's pool at the
    same moment, so a test with a small caller's pool judges the reply
    pool and nothing else. The workers of the other locks answer each
    ping over the caller's pool as well, on 4.4.2 too, so their answers
    are taken one at a time: with all of them at once, a pool with a
    limit of two runs out under a slow scheduler and the count after
    the ping raises `MaxConnectionsError` (seen on PyPy).
    """

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        reply_pool: typing.Any,
    ) -> None:
        self.parked: list[threading.Thread] = []
        #: The threads whose park ran out before they were let go. A
        #: park that runs out frees its reply connection on its own, so
        #: a test that counts parked threads must also see none here.
        self.expired: list[threading.Thread] = []
        #: The threads that were let go, and `None` once all of them are.
        self._let_go: set[threading.Thread | None] = set()
        self._changed: threading.Condition = threading.Condition()
        original: typing.Callable[..., typing.Any] = client.PubSub.subscribe
        waits: _ReplyWaits = self
        test_thread: threading.Thread = threading.current_thread()

        def subscribe(
            pubsub: client.PubSub,
            *args: typing.Any,
            **kwargs: typing.Any,
        ) -> typing.Any:
            result: typing.Any = original(pubsub, *args, **kwargs)
            thread: threading.Thread = threading.current_thread()
            if (
                pubsub.connection_pool is reply_pool
                and thread is not test_thread
            ):
                waits._park(thread)
            return result

        monkeypatch.setattr(client.PubSub, 'subscribe', subscribe)
        answering: threading.Lock = threading.Lock()
        handler: typing.Callable[..., None] = redis.RedisLock.channel_handler

        def channel_handler(
            lock: redis.RedisLock,
            message: dict[str, str],
        ) -> None:
            with answering:
                handler(lock, message)

        monkeypatch.setattr(
            redis.RedisLock, 'channel_handler', channel_handler
        )

    def _park(self, thread: threading.Thread) -> None:
        """Hold ``thread`` until it, or every thread, is let go."""
        with self._changed:
            self.parked.append(thread)
            if not self._changed.wait_for(
                lambda: not self._let_go.isdisjoint((thread, None)),
                _PARK_TIMEOUT,
            ):
                self.expired.append(thread)

    def let_go(self, thread: threading.Thread | None = None) -> None:
        """Let ``thread`` go for good, or every thread when none is named."""
        with self._changed:
            self._let_go.add(thread)
            self._changed.notify_all()


def _outcome(operation: typing.Callable[[], object]) -> object:
    """Return what ``operation`` returns, or the exception it raises."""
    try:
        return operation()
    except Exception as error:  # noqa: BLE001 - the outcome is the row
        return error


def _reply_wait(lock: redis.RedisLock, operation: str) -> object:
    """Return the outcome of the ``operation`` of ``lock`` that reads a reply.

    ``'probe'`` probes. Every other operation is an ``acquire`` that
    does not wait for the channel.
    """
    if operation == 'probe':
        return _outcome(lock.probe)
    return _outcome(functools.partial(lock.acquire, timeout=0))


#: A caller's pool and the reply waits open on it at one moment: the
#: pool class, the limit the caller gives its pool (`None` for the one
#: of the class) and the number of waits. A pool that raises at its
#: limit has more waits than its class gives a pool by itself and than
#: the caller gave its own. A pool that waits has as many as the caller
#: sized it for, which is more than its class gives by itself.
_HERDS: list[typing.Any] = [
    pytest.param(
        _SmallPool,
        None,
        _SMALL_LIMIT * 2 + 1,
        id='raises-with-the-limit-of-its-class',
    ),
    pytest.param(
        _SmallPool,
        _SMALL_LIMIT + 1,
        _SMALL_LIMIT * 2 + 1,
        id='raises-with-a-limit-below-the-waits',
    ),
    pytest.param(
        _SmallBlockingPool,
        _SMALL_LIMIT * 4,
        _SMALL_LIMIT + 1,
        id='waits-and-is-sized-for-the-waits',
    ),
]


@pytest.mark.parametrize(('pool_class', 'limit', 'waiting'), _HERDS)
@pytest.mark.parametrize('operation', ['probe', 'acquire', 'fenced'])
def test_reply_waits_open_at_one_moment_are_all_served(
    monkeypatch: pytest.MonkeyPatch,
    pool_class: type[ConnectionPool],
    limit: int | None,
    waiting: int,
    operation: str,
) -> None:
    """No reply wait fails because of the others open at that moment.

    Many locks on one caller's client read a reply at the same moment.
    Each probes a held channel, from ``probe`` or from ``acquire``, or
    confirms the fenced grant of a free channel of its own. On 4.4.2
    the probes read their replies on the caller's pool, and a fenced
    ``acquire`` of a free channel read no reply at all.

    On a pool that raises at its limit, a reply pool with the limit of
    the class or with the caller's raises for the wait beyond it, out
    of ``probe`` or ``acquire``. The fenced acquires of free channels
    all succeeded on 4.4.2 whatever those two limits were, so the reply
    pool of such a pool has neither of the two: its limit is one of the
    library's own, far above both. On a pool that waits, the caller
    sized its pool above its class for these waits, and a reply pool
    with the limit of the class blocks the wait beyond it.

    Each wait is started once the one before it is parked, and let go
    once the one before it is done. A parked wait holds no connection
    of the caller's pool, so that pool never has to serve two of these
    threads at the same moment and no load on the machine decides the
    outcome.
    """
    fenced: bool = operation == 'fenced'
    connection: client.Redis = _caller_client(
        pool_class,
        max_connections=limit,
    )
    channel: str = str(random.random())
    holder: redis.RedisLock = redis.RedisLock(
        channel,
        connection=_another_client(connection),
        thread_sleep_time=0.01,
    )
    locks: list[redis.RedisLock] = [
        redis.RedisLock(
            str(random.random()) if fenced else channel,
            connection=connection,
            thread_sleep_time=0.01,
            unavailable_timeout=_PARK_TIMEOUT,
            fencing=fenced,
        )
        for _ in range(waiting)
    ]
    outcomes: list[object] = []
    threads: list[threading.Thread] = [
        threading.Thread(
            target=lambda lock=lock: outcomes.append(
                _reply_wait(lock, operation)
            ),
            daemon=True,
        )
        for lock in locks
    ]
    holder.acquire()
    waits: _ReplyWaits = _ReplyWaits(
        monkeypatch,
        _reply_pool(locks[0], connection),
    )

    def settled(started: int) -> bool:
        """Report whether every wait started so far is parked or done."""
        return len(waits.parked) + len(outcomes) >= started

    try:
        for started, thread in enumerate(threads, start=1):
            thread.start()
            _wait_for(functools.partial(settled, started), _PARK_TIMEOUT)
        assert outcomes == []
        assert len(waits.parked) == waiting
        for thread in threads:
            waits.let_go(thread)
            thread.join(_PARK_TIMEOUT)
    finally:
        waits.let_go()
        for thread in threads:
            thread.join(_PARK_TIMEOUT)
        for lock in locks:
            lock.release()
        holder.release()

    assert waits.expired == []
    if operation == 'probe':
        assert [
            [
                found.holder_id
                for found in typing.cast('list[typing.Any]', seen)
            ]
            for seen in outcomes
        ] == [[holder.holder_id]] * waiting
    elif operation == 'acquire':
        assert [type(outcome) for outcome in outcomes] == (
            [exceptions.AlreadyLocked] * waiting
        )
    else:
        assert outcomes == locks


@pytest.mark.parametrize(('pool_class', 'limit', 'waiting'), _HERDS)
def test_self_checks_open_at_one_moment_lose_no_lock(
    monkeypatch: pytest.MonkeyPatch,
    pool_class: type[ConnectionPool],
    limit: int | None,
    waiting: int,
) -> None:
    """No held lock is lost because the self-checks of others overlap.

    As the test above, for the reply wait of a self-check. A reply pool
    with a limit cannot open the check beyond it: on a pool that
    raises, that lock reports itself lost. Every self-check is parked
    from the first one on, and only the moment at which all of them are
    open is judged, so no check has to finish in its budget: a check
    reports nothing while it is parked. Each lock is released as its
    own check is let go, one lock after the other.
    """
    connection: client.Redis = _caller_client(
        pool_class,
        max_connections=limit,
    )
    locks: list[redis.RedisLock] = [
        _reuse_lock(connection, self_check_interval=_REUSE_BUDGET / 5)
        for _ in range(waiting)
    ]
    waits: _ReplyWaits = _ReplyWaits(
        monkeypatch,
        _reply_pool(locks[0], connection),
    )
    try:
        for lock in locks:
            lock.acquire(timeout=0)
        _wait_for(
            lambda: len(waits.parked) >= waiting or any(map(_lost, locks)),
            _PARK_TIMEOUT,
        )
        assert [_lost(lock) for lock in locks] == [False] * waiting
        assert len(waits.parked) == waiting
    finally:
        for lock in locks:
            # A check runs on the worker thread of its lock. A lock that
            # was never acquired has none, and `None` lets every check
            # go.
            waits.let_go(lock.thread)
            lock.release()
    assert waits.expired == []


@pytest.mark.parametrize(
    'timeout',
    [_REUSE_BUDGET / 10, 0],
    ids=['pool-that-waits', 'pool-that-never-waits'],
)
def test_wait_on_an_exhausted_reply_pool_is_the_callers(
    timeout: float,
) -> None:
    """A reply pool waits as long as the caller's pool and queues like it.

    With every connection of the reply pool taken, the next reply wait
    raises what the caller's own pool raises when it is exhausted, after
    the wait the caller chose and not after the longer one of the class.

    A ``BlockingConnectionPool`` with a wait of zero raises at its
    limit as a plain pool does. It is still taken for a pool that
    waits, because a pool is told apart by its class, and gets what
    such a pool gets: the caller's limit and the caller's wait, so its
    reply pool raises at once beyond that limit.
    """
    connection: client.Redis = _caller_client(
        _SmallBlockingPool,
        max_connections=_SMALL_LIMIT + 1,
        timeout=timeout,
        queue_class=queue.Queue,
    )
    caller_pool: typing.Any = connection.connection_pool
    lock: redis.RedisLock = _reuse_lock(connection)
    response_client: client.Redis = lock._get_response_client(connection)
    reply_pool: typing.Any = response_client.connection_pool
    assert reply_pool is not caller_pool
    assert reply_pool.max_connections == caller_pool.max_connections
    assert reply_pool.timeout == caller_pool.timeout
    assert reply_pool.queue_class is queue.Queue
    assert type(reply_pool.pool) is queue.Queue
    open_waits: list[client.PubSub] = []
    try:
        for _ in range(reply_pool.max_connections):
            open_waits.append(lock._get_pubsub(response_client))
            open_waits[-1].subscribe(str(random.random()))
        late: client.PubSub = lock._get_pubsub(response_client)
        with pytest.raises(
            redis_exceptions.ConnectionError,
            match='No connection available',
        ):
            late.subscribe(str(random.random()))
    finally:
        for pubsub in open_waits:
            pubsub.close()
        lock.release()


def test_reply_pool_of_a_pool_that_waits_for_ever_waits_for_ever(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller's pool without a wait gives a reply pool without one.

    The caller built its blocking pool with ``timeout=None``: a caller
    of that pool waits for a connection until one is handed back. On
    4.4.2 a reply wait on it did the same and was served. A reply pool
    with the wait of the class would raise for that wait once the wait
    of the class had passed. With every connection of the reply pool
    taken, the next reply wait is asked to wait without an end, is
    still waiting when the test looks, and is served as soon as one of
    the others closes. No time is measured.
    """
    connection: client.Redis = _caller_client(
        _SmallBlockingPool,
        max_connections=_SMALL_LIMIT + 1,
        timeout=None,
    )
    lock: redis.RedisLock = _reuse_lock(connection)
    response_client: client.Redis = lock._get_response_client(connection)
    reply_pool: typing.Any = response_client.connection_pool
    open_waits: list[client.PubSub] = []
    asked_to_wait: list[float | None] = []
    waiting: threading.Event = threading.Event()
    outcomes: list[object] = []
    take: typing.Callable[..., typing.Any] = reply_pool.pool.get

    def get(block: bool = True, timeout: float | None = None) -> typing.Any:
        asked_to_wait.append(timeout)
        waiting.set()
        return take(block=block, timeout=timeout)

    late: client.PubSub = lock._get_pubsub(response_client)
    thread: threading.Thread = threading.Thread(
        target=lambda: outcomes.append(
            _outcome(functools.partial(late.subscribe, str(random.random())))
        ),
        daemon=True,
    )
    try:
        for _ in range(reply_pool.max_connections):
            open_waits.append(lock._get_pubsub(response_client))
            open_waits[-1].subscribe(str(random.random()))
        monkeypatch.setattr(reply_pool.pool, 'get', get)
        thread.start()
        assert waiting.wait(_PARK_TIMEOUT)
        assert asked_to_wait == [None]
        assert outcomes == []
        open_waits.pop().close()
        thread.join(_PARK_TIMEOUT)
        assert outcomes == [None]
    finally:
        for pubsub in open_waits:
            pubsub.close()
        thread.join(_PARK_TIMEOUT)
        late.close()
        lock.release()


@pytest.mark.parametrize(
    'named',
    [
        'no-limit',
        'a-limit-above-the-class',
        'a-limit-below-the-class',
        'a-limit-above-the-fixed-one',
    ],
)
def test_reply_pool_of_a_redis_py_pool_that_raises_has_one_fixed_limit(
    named: str,
) -> None:
    """The reply pool of a ``ConnectionPool`` has the limit of the library.

    Whatever limit the caller gave its pool, and whatever the class
    gives a pool by itself in this release of redis-py, the reply pool
    has the one limit the library gives every such pool. Some releases
    of redis-py give a pool less than that by themselves and some give
    it more. The caller's own pool keeps the limit it had. Nothing
    connects here.
    """
    of_the_class: int = _bare_pool_client(
        ConnectionPool
    ).connection_pool.max_connections
    limits: dict[str, int | None] = {
        'no-limit': None,
        'a-limit-above-the-class': of_the_class + 1,
        'a-limit-below-the-class': 1,
        'a-limit-above-the-fixed-one': _PLAIN_REPLY_LIMIT * 2,
    }
    connection: client.Redis = _bare_pool_client(
        ConnectionPool,
        max_connections=limits[named],
    )
    limit: int = connection.connection_pool.max_connections
    lock: redis.RedisLock = _reuse_lock(connection)

    reply_pool: typing.Any = _reply_pool(lock, connection)

    assert type(reply_pool) is ConnectionPool
    assert reply_pool is not connection.connection_pool
    assert reply_pool.max_connections == _PLAIN_REPLY_LIMIT
    assert connection.connection_pool.max_connections == limit
    assert _shared_reply_pool(connection) is reply_pool
    lock.release()


@pytest.mark.parametrize(
    'pool_kwargs',
    [
        {'timeout': None},
        {'timeout': True},
        {'timeout': _REUSE_BUDGET, 'queue_class': queue.Queue},
    ],
    ids=[
        'waits-for-ever',
        'a-bool-for-a-wait',
        'a-wait-and-a-queue-class',
    ],
)
@pytest.mark.parametrize(
    'above',
    [True, False],
    ids=['above-the-class', 'below-the-class'],
)
def test_reply_pool_of_a_redis_py_pool_that_waits_is_never_the_smaller_one(
    pool_kwargs: dict[str, typing.Any],
    above: bool,
) -> None:
    """The reply pool has the larger of the caller's limit and the class's.

    That is the reply pool of a ``BlockingConnectionPool``. The limit
    the class gives a pool whose caller names none is read from such a
    pool, because it differs between releases of redis-py. A caller's
    limit above it is taken, so the caller's pool serves the reply
    waits it was sized for. A caller's limit below it is not: the reply
    pool then keeps the limit of the class, which is what it had before
    the caller's limit was looked at. The wait and the queue class are
    the caller's in both cases. Nothing connects here.
    """
    class_limit: int = _bare_pool_client(
        BlockingConnectionPool
    ).connection_pool.max_connections
    limit: int = class_limit + 1 if above else 1
    connection: client.Redis = _bare_pool_client(
        BlockingConnectionPool,
        max_connections=limit,
        **pool_kwargs,
    )
    lock: redis.RedisLock = _reuse_lock(connection)

    reply_pool: typing.Any = _reply_pool(lock, connection)

    assert type(reply_pool) is BlockingConnectionPool
    assert reply_pool is not connection.connection_pool
    assert reply_pool.max_connections == max(limit, class_limit)
    for name, value in pool_kwargs.items():
        assert getattr(reply_pool, name) == value
    lock.release()


class _GuardedLimits:
    """Pool mixin that records each read of a limit and can refuse it.

    redis-py reads the limits of a pool itself when the pool is built,
    builds a connection or waits for one. A test therefore empties
    `limit_reads` right before the derivation it judges, and sends no
    command over a pool whose wait it refuses.
    """

    def __init__(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        #: The limits read so far, by name, in the order of the reads.
        self.limit_reads: list[str] = []
        #: What reading a limit raises, by the name of the limit.
        self.refused: dict[str, type[Exception]] = {}
        super().__init__(*args, **kwargs)

    def __getattribute__(self, name: str) -> typing.Any:
        if name in redis._POOL_LIMITS:
            self.limit_reads.append(name)
            if name in self.refused:
                raise self.refused[name](f'this pool has no {name}')
        return super().__getattribute__(name)


class _GuardedPool(_GuardedLimits, _SmallPool):
    """A pool that raises at its limit, with `_GuardedLimits`."""


class _GuardedBlockingPool(_GuardedLimits, _SmallBlockingPool):
    """A pool that waits at its limit, with `_GuardedLimits`."""


def test_limits_of_a_pool_that_raises_are_never_read() -> None:
    """The reply pool of a pool that raises owes nothing to its limits.

    None of the three is read from the caller's pool, by the lock that
    derives the reply pool or by a lock that finds it. So a limit that
    raises when it is read changes nothing, and neither does a limit
    the caller assigns to its pool later: the locks go on sharing the
    one reply pool, and nothing of the limits is kept with it. A wait
    the caller put on a pool whose class never waits is no argument of
    that class, and no connection of the reply pool is handed it.
    """
    connection: client.Redis = _caller_client(
        _GuardedPool,
        max_connections=_SMALL_LIMIT * 4,
    )
    caller_pool: typing.Any = connection.connection_pool
    caller_pool.timeout = _REUSE_BUDGET
    caller_pool.refused = dict.fromkeys(redis._POOL_LIMITS, RuntimeError)
    caller_pool.limit_reads.clear()
    first: redis.RedisLock = _reuse_lock(connection)

    response_client: client.Redis = first._get_response_client(connection)

    assert response_client is not connection
    reply_pool: typing.Any = response_client.connection_pool
    assert type(reply_pool) is _GuardedPool
    assert reply_pool is not caller_pool
    assert not hasattr(reply_pool, 'timeout')
    assert 'timeout' not in reply_pool.connection_kwargs
    entry: redis._SharedResponsePool | None = _shared_entry(connection)
    assert entry is not None
    assert entry.pool is reply_pool
    assert entry.kwargs.keys().isdisjoint(redis._POOL_LIMITS)
    caller_pool.max_connections = _SMALL_LIMIT * 8
    assert _reply_pool(_reuse_lock(connection), connection) is reply_pool
    assert caller_pool.limit_reads == []
    first.release()


class _SizeArgumentPool(_RecordingPool):
    """A pool that raises and takes its limit as ``size`` and no other way.

    Handed ``max_connections`` it raises the ``TypeError`` of an
    argument given twice.
    """

    def __init__(
        self,
        connection_class: typing.Any,
        size: int = _SMALL_LIMIT,
        **connection_kwargs: typing.Any,
    ) -> None:
        super().__init__(
            connection_class=connection_class,
            max_connections=size,
            **connection_kwargs,
        )


def test_reply_pool_gets_its_limit_whatever_the_class_calls_its_own() -> None:
    """A pool that raises needs no constructor argument for its reply pool.

    The pool class of the caller takes its limit as ``size`` and would
    raise if it were handed ``max_connections``. The reply pool is
    built from the connection arguments alone and is given its limit
    afterwards, so it opens more reply waits than the class gives a
    pool by itself and than the caller gave its own.
    """
    connection: client.Redis = _caller_client(
        _SizeArgumentPool,
        size=_SMALL_LIMIT + 1,
    )
    lock: redis.RedisLock = _reuse_lock(connection)
    response_client: client.Redis = lock._get_response_client(connection)
    assert response_client is not connection
    assert type(response_client.connection_pool) is _SizeArgumentPool
    open_waits: list[client.PubSub] = []
    try:
        for _ in range(_SMALL_LIMIT * 2 + 1):
            open_waits.append(lock._get_pubsub(response_client))
            open_waits[-1].subscribe(str(random.random()))
    finally:
        for pubsub in open_waits:
            pubsub.close()
        lock.release()


class _RoomyPool(_RecordingPool):
    """A pool that raises, with more room by itself than a reply pool gets."""

    def __init__(
        self,
        connection_class: typing.Any,
        max_connections: int | None = None,
        **connection_kwargs: typing.Any,
    ) -> None:
        super().__init__(
            connection_class=connection_class,
            max_connections=max_connections or _PLAIN_REPLY_LIMIT * 2,
            **connection_kwargs,
        )


def test_class_with_a_larger_limit_gets_the_fixed_reply_limit() -> None:
    """The limit of the library replaces a larger one of the class.

    The pool class gives a pool more connections by itself than the
    library gives a reply pool. The reply pool has the limit of the
    library all the same, so that a class which builds from the
    attribute builds from the same number in every release of redis-py.
    The caller's pool keeps what its class gave it.
    """
    connection: client.Redis = _caller_client(_RoomyPool)
    lock: redis.RedisLock = _reuse_lock(connection)

    reply_pool: typing.Any = _reply_pool(lock, connection)

    assert type(reply_pool) is _RoomyPool
    assert reply_pool is not connection.connection_pool
    assert connection.connection_pool.max_connections == (
        _PLAIN_REPLY_LIMIT * 2
    )
    assert reply_pool.max_connections == _PLAIN_REPLY_LIMIT
    lock.release()


class _WaitsWithoutTheBaseClassPool(_SmallPool):
    """A pool with a wait of its own that is no ``BlockingConnectionPool``."""

    def __init__(
        self,
        connection_class: typing.Any,
        max_connections: int | None = None,
        timeout: float | None = _PARK_TIMEOUT * 2,
        **connection_kwargs: typing.Any,
    ) -> None:
        super().__init__(
            connection_class=connection_class,
            max_connections=max_connections,
            **connection_kwargs,
        )
        self.timeout: float | None = timeout


def test_pool_with_a_wait_of_its_own_counts_as_one_that_raises() -> None:
    """A pool class taken for the wrong kind still gets a reply pool.

    A pool is told apart by its class: only a ``BlockingConnectionPool``
    counts as a pool that waits. A class with a wait of its own that
    derives from ``ConnectionPool`` alone gets what a pool that raises
    gets. Its reply pool is built from the connection arguments alone,
    so it has the wait of the class and not the caller's, and its
    ``max_connections`` is set to the limit of the library afterwards.
    The lock does not read its replies on the caller's command
    connection because of it.
    """
    connection: client.Redis = _caller_client(
        _WaitsWithoutTheBaseClassPool,
        max_connections=_SMALL_LIMIT * 4,
        timeout=_REUSE_BUDGET,
    )
    lock: redis.RedisLock = _reuse_lock(connection)

    response_client: client.Redis = lock._get_response_client(connection)

    assert response_client is not connection
    reply_pool: typing.Any = response_client.connection_pool
    assert type(reply_pool) is _WaitsWithoutTheBaseClassPool
    assert reply_pool is not connection.connection_pool
    assert reply_pool.timeout == _PARK_TIMEOUT * 2
    assert reply_pool.max_connections == _PLAIN_REPLY_LIMIT
    assert _shared_reply_pool(connection) is reply_pool
    lock.release()


#: The most slots a pool class of these tests builds from its limit:
#: far more than the reply pool of the library asks of it, and little
#: enough to build in a test.
_BUILD_BOUND: int = _PLAIN_REPLY_LIMIT * 4


class _TooManySlotsError(MemoryError):
    """A pool class of these tests was asked to build beyond its bound."""


def _slots_to_build(pool: ConnectionPool) -> int:
    """Return the limit of ``pool``, or raise where it cannot be built from.

    A limit beyond `_BUILD_BOUND` raises before anything is built, so
    that a limit no machine has the memory for costs a test an
    exception and not the memory.
    """
    slots: int = pool.max_connections
    if slots > _BUILD_BOUND:
        raise _TooManySlotsError(f'this pool will not build {slots} slots')
    return slots


class _LazyTablePool(_SmallPool):
    """A pool that raises and builds a table at its first connection.

    The table has a slot per connection the pool may have at that
    moment, which is not what its constructor was given once somebody
    has assigned ``max_connections`` since.
    """

    def get_connection(
        self, *args: typing.Any, **kwargs: typing.Any
    ) -> typing.Any:
        if 'table' not in vars(self):
            self.table: list[None] = [None] * _slots_to_build(self)
        return super().get_connection(*args, **kwargs)


class _SlotQueuePool(_SmallPool):
    """A pool that fills a queue with a slot per connection in ``reset``.

    That is what ``BlockingConnectionPool`` does, here in a class that
    does not derive from it. redis-py calls ``reset`` from the
    constructor, and again from ``_checkpid`` when a pool finds itself
    in another process than the one that built it, which is what the
    first connection asked of it in a forked child does.
    """

    def reset(self) -> None:
        super().reset()
        self.slots: queue.LifoQueue[None] = queue.LifoQueue(
            _slots_to_build(self)
        )
        while not self.slots.full():
            self.slots.put_nowait(None)


def test_class_that_builds_from_its_limit_refuses_one_past_its_bound() -> None:
    """The pool classes above raise for a limit they will not build from.

    A limit beyond `_BUILD_BOUND` costs such a class an exception at
    its first connection, before it has built anything. That is how a
    limit no table can be built from shows in the tests below, on every
    release of redis-py.
    """
    connection: client.Redis = _caller_client(
        _LazyTablePool,
        max_connections=_BUILD_BOUND + 1,
    )

    with pytest.raises(_TooManySlotsError):
        connection.ping()

    assert 'table' not in vars(connection.connection_pool)


def _lock_on_a_pool_that_builds(
    pool_class: type[ConnectionPool],
    **kwargs: typing.Any,
) -> redis.RedisLock:
    """Return a lock on a caller's client whose pool builds from its limit.

    The caller's pool has a small limit of its own and the class gives
    a pool a small one by itself, so the reply pool is the only pool
    here with another limit. The lock has a long budget for every reply
    it waits for.
    """
    return redis.RedisLock(
        str(random.random()),
        connection=_caller_client(
            pool_class,
            max_connections=_SMALL_LIMIT + 1,
        ),
        thread_sleep_time=0.01,
        unavailable_timeout=_CHECK_BUDGET,
        interrupt_on_lost=False,
        **kwargs,
    )


def _probe_while_held(lock: redis.RedisLock) -> tuple[list[str], str]:
    """Return who ``lock`` sees in a probe, and who held its channel then."""
    holder: redis.RedisLock = redis.RedisLock(
        lock.channel,
        connection=_another_client(lock.get_connection()),
        thread_sleep_time=0.01,
    )
    holder.acquire()
    try:
        return (
            [found.holder_id for found in lock.probe()],
            holder.holder_id,
        )
    finally:
        holder.release()


def test_probe_on_a_pool_class_that_builds_from_its_limit() -> None:
    """The limit of a reply pool is a number its class can build from.

    The caller's pool class builds a table with a slot per connection
    at its first connection. On 4.4.2 the replies were read on the
    caller's pool, whose table has the few slots the caller asked for.
    The reply pool gets its limit from the library after it is built,
    and its table is built from that limit at the first reply wait. A
    limit no table can be built from fails every probe on such a class.
    """
    lock: redis.RedisLock = _lock_on_a_pool_that_builds(_LazyTablePool)
    try:
        seen, holder_id = _probe_while_held(lock)
        assert seen == [holder_id]
        callers_pool: typing.Any = lock.get_connection().connection_pool
        reply_pool: typing.Any = _reply_pool(lock, lock.get_connection())
        assert len(reply_pool.table) == _PLAIN_REPLY_LIMIT
        assert len(callers_pool.table) == _SMALL_LIMIT + 1
    finally:
        lock.release()


def test_fenced_acquire_on_a_pool_class_that_builds_from_its_limit() -> None:
    """As the test above, for the confirm of a fenced grant.

    A fenced ``acquire`` of a free channel read no reply on 4.4.2 and
    was granted. The confirm of the grant reads one on the reply pool.
    """
    lock: redis.RedisLock = _lock_on_a_pool_that_builds(
        _LazyTablePool,
        fencing=True,
    )
    try:
        lock.acquire(timeout=0)
        assert lock.fence_token is not None
        lock.ensure_held()
    finally:
        lock.release()


def test_self_check_on_a_pool_class_that_builds_from_its_limit() -> None:
    """As the tests above, for the first self-check of a held lock.

    A check that cannot get a connection of the reply pool reports a
    healthy lock lost.
    """
    lock: redis.RedisLock = _lock_on_a_pool_that_builds(
        _LazyTablePool,
        self_check_interval=_CHECK_BUDGET,
    )
    try:
        lock.acquire(timeout=0)
        assert _passes_a_self_check(lock)
        assert not lock.lost
        lock.ensure_held()
    finally:
        lock.release()


def test_reply_wait_is_answered_after_the_reset_of_a_forked_child() -> None:
    """A reply pool whose class fills a queue in ``reset`` survives a fork.

    The first reply wait in a forked child makes redis-py call
    ``reset`` on the reply pool, because the pool was built by another
    process. Here the pool is told that another process built it, so
    the same call is made without a fork. ``reset`` fills its queue
    from the limit the pool has by then, which is the one the library
    assigned after the build and not the one of the constructor. A
    limit no queue can be filled to keeps the child inside that loop.
    """
    lock: redis.RedisLock = _lock_on_a_pool_that_builds(_SlotQueuePool)
    try:
        seen, holder_id = _probe_while_held(lock)
        assert seen == [holder_id]
        reply_pool: typing.Any = _reply_pool(lock, lock.get_connection())
        assert reply_pool.slots.qsize() == _SMALL_LIMIT

        reply_pool.pid = os.getpid() + 1
        seen, holder_id = _probe_while_held(lock)

        assert seen == [holder_id]
        assert reply_pool.pid == os.getpid()
        assert reply_pool.slots.qsize() == _PLAIN_REPLY_LIMIT
    finally:
        lock.release()


@pytest.mark.parametrize(
    ('pool_class', 'pool_kwargs', 'waiting'),
    [
        (
            _SmallPool,
            {'max_connections': _SMALL_LIMIT + 1},
            _SMALL_LIMIT * 2 + 1,
        ),
        (
            _SmallBlockingPool,
            {'max_connections': _SMALL_LIMIT + 1, 'timeout': _REUSE_BUDGET},
            _SMALL_LIMIT + 1,
        ),
    ],
    ids=['pool-that-raises', 'pool-that-waits'],
)
def test_lock_with_its_own_connection_gets_a_reply_pool_like_any_other(
    pool_class: type[ConnectionPool],
    pool_kwargs: dict[str, typing.Any],
    waiting: int,
) -> None:
    """A lock that builds its connection has its reply pool built alike.

    The lock is given ``redis_kwargs`` with a ``connection_pool`` that
    has more connections than its class gives a pool by itself, and
    builds its client on it. The lock shares no reply pool, and the one
    it derives is built as the shared one is: with the limit of the
    library for a pool that raises, where more reply waits open than
    the limit of the class and the caller's allow, and with the limit
    and the wait of the pool in ``redis_kwargs`` for a pool that waits.
    """
    pool: typing.Any = _caller_client(
        pool_class, **pool_kwargs
    ).connection_pool
    lock: redis.RedisLock = redis.RedisLock(
        str(random.random()),
        redis_kwargs={'connection_pool': pool},
        thread_sleep_time=0.01,
        unavailable_timeout=_REUSE_BUDGET,
    )
    connection: client.Redis = lock.get_connection()
    assert connection.connection_pool is pool

    response_client: client.Redis = lock._get_response_client(connection)

    assert response_client is not connection
    reply_pool: typing.Any = response_client.connection_pool
    assert type(reply_pool) is pool_class
    assert reply_pool is not pool
    assert _shared_entry(connection) is None
    assert reply_pool.max_connections >= waiting
    assert getattr(reply_pool, 'timeout', None) == pool_kwargs.get('timeout')
    open_waits: list[client.PubSub] = []
    try:
        for _ in range(waiting):
            open_waits.append(lock._get_pubsub(response_client))
            open_waits[-1].subscribe(str(random.random()))
    finally:
        for pubsub in open_waits:
            pubsub.close()
        lock.release()


def test_lock_that_sizes_its_own_pool_gets_the_fixed_reply_limit() -> None:
    """``redis_kwargs`` that size the pool of a lock do not size its replies.

    The lock builds its client from ``max_connections`` alone, so the
    pool is a ``ConnectionPool`` of redis-py with that limit, and its
    reply pool has the limit the library gives every such pool. Nothing
    connects here.
    """
    lock: redis.RedisLock = redis.RedisLock(
        str(random.random()),
        redis_kwargs={'max_connections': 1},
    )
    connection: client.Redis = lock.get_connection()
    assert type(connection.connection_pool) is ConnectionPool
    assert connection.connection_pool.max_connections == 1

    reply_pool: typing.Any = _reply_pool(lock, connection)

    assert type(reply_pool) is ConnectionPool
    assert reply_pool is not connection.connection_pool
    assert reply_pool.max_connections == _PLAIN_REPLY_LIMIT
    assert connection.connection_pool.max_connections == 1
    assert _shared_entry(connection) is None
    lock.release()


class _FixedLimitPool(_SmallPool):
    """A pool that raises and lets nobody assign its limit once it is built."""

    def __setattr__(self, name: str, value: typing.Any) -> None:
        if name == 'max_connections' and name in vars(self):
            raise RuntimeError('the limit of this pool is fixed')
        super().__setattr__(name, value)


def test_reply_pool_that_refuses_a_new_limit_keeps_its_own() -> None:
    """A reply pool that cannot be given another limit is still used.

    The pool class of the caller raises when its ``max_connections`` is
    assigned after the pool is built. The reply pool then stays as it
    was built, with the limit of its class. What the assignment raised
    never leaves the derivation, and the lock does not read its replies
    on the caller's command connection because of it.
    """
    connection: client.Redis = _caller_client(
        _FixedLimitPool,
        max_connections=_SMALL_LIMIT * 4,
    )
    lock: redis.RedisLock = _reuse_lock(connection)

    response_client: client.Redis = lock._get_response_client(connection)

    assert response_client is not connection
    reply_pool: typing.Any = response_client.connection_pool
    assert type(reply_pool) is _FixedLimitPool
    assert reply_pool.max_connections == _SMALL_LIMIT
    assert _shared_reply_pool(connection) is reply_pool
    lock.release()


class _SizeArgumentBlockingPool(_RecordingBlockingPool):
    """A pool that waits and takes its limit as ``size`` and no other way.

    Handed ``max_connections`` it raises the ``TypeError`` of an
    argument given twice.
    """

    def __init__(
        self,
        size: int = _SMALL_LIMIT,
        **kwargs: typing.Any,
    ) -> None:
        super().__init__(max_connections=size, **kwargs)


class _KeepsEveryArgumentPool(_RecordingBlockingPool):
    """A pool that waits and hands a limit it does not know to a connection.

    Handed ``max_connections`` it raises nothing. The argument lands
    among the connection arguments, and the first connection the pool
    builds is given it.
    """

    def __init__(
        self,
        size: int = _SMALL_LIMIT,
        **kwargs: typing.Any,
    ) -> None:
        unknown: dict[str, typing.Any] = {
            name: kwargs.pop(name)
            for name in ('max_connections',)
            if name in kwargs
        }
        super().__init__(max_connections=size, **kwargs)
        self.connection_kwargs.update(unknown)


class _RefusesALimitPool(_SizeArgumentBlockingPool):
    """A pool that waits, checks its arguments and refuses a limit by name."""

    #: What the constructor raises when handed ``max_connections``.
    refusal: type[Exception] = ValueError

    def __init__(
        self,
        size: int = _SMALL_LIMIT,
        **kwargs: typing.Any,
    ) -> None:
        if 'max_connections' in kwargs:
            raise self.refusal('this pool is sized with size')
        super().__init__(size=size, **kwargs)


class _LacksALimitPool(_RefusesALimitPool):
    """As `_RefusesALimitPool`, with the error of a missing attribute."""

    refusal: type[Exception] = AttributeError


class _BreaksOnALimitPool(_RefusesALimitPool):
    """As `_RefusesALimitPool`, with an error no caller would expect."""

    refusal: type[Exception] = RuntimeError


@pytest.mark.parametrize(
    'pool_class',
    [
        _SizeArgumentBlockingPool,
        _RefusesALimitPool,
        _LacksALimitPool,
        _BreaksOnALimitPool,
        _KeepsEveryArgumentPool,
    ],
)
def test_pool_class_that_takes_no_limit_still_gets_a_reply_pool(
    pool_class: type[ConnectionPool],
) -> None:
    """A pool class that cannot be told the caller's limit keeps its own.

    The caller's pool waits at its limit and has a higher one than its
    class gives by itself, under an argument name the derivation does
    not know. Whatever the second build raises for the caller's limit,
    the reply pool is the one of the first build, with the limit of the
    class. The lock never reads its replies on the caller's command
    connection because of it, the error never leaves the derivation,
    and no argument the pool class did not ask for reaches a
    connection.
    """
    connection: client.Redis = _caller_client(
        pool_class,
        size=_SMALL_LIMIT * 4,
    )
    assert connection.connection_pool.max_connections == _SMALL_LIMIT * 4
    lock: redis.RedisLock = _reuse_lock(connection)

    response_client: client.Redis = lock._get_response_client(connection)

    assert response_client is not connection
    reply_pool: typing.Any = response_client.connection_pool
    assert type(reply_pool) is pool_class
    assert reply_pool.max_connections == _SMALL_LIMIT
    assert 'max_connections' not in reply_pool.connection_kwargs
    assert _shared_reply_pool(connection) is reply_pool
    reading: client.PubSub = lock._get_pubsub(response_client)
    try:
        reading.subscribe(str(random.random()))
    finally:
        reading.close()
        lock.release()


def _built_once_queue(
    error: type[Exception],
) -> type[queue.LifoQueue[typing.Any]]:
    """Return a queue class that is built once and raises ``error`` after."""
    built: list[int] = []

    class _BuiltOnce(queue.LifoQueue[typing.Any]):
        def __init__(self, maxsize: int = 0) -> None:
            built.append(maxsize)
            if len(built) > 1:
                raise error('this queue exists already')
            super().__init__(maxsize)

    return _BuiltOnce


@pytest.mark.parametrize('error', [RuntimeError, KeyError, OSError])
def test_queue_class_that_cannot_be_built_again_is_left_to_the_class(
    error: type[Exception],
) -> None:
    """A second build that raises keeps the pool of the first build.

    The queue class of the caller's pool can be built once, for that
    pool, and raises when the reply pool is built with it. Whatever it
    raises stays inside the derivation: the reply pool is the one that
    was built before the caller's limits were looked at, with the queue
    class, the limit and the wait of its class.
    """
    of_the_class: typing.Any = _caller_client(
        _SmallBlockingPool
    ).connection_pool
    connection: client.Redis = _caller_client(
        _SmallBlockingPool,
        max_connections=_SMALL_LIMIT * 4,
        timeout=_REUSE_BUDGET,
        queue_class=_built_once_queue(error),
    )
    lock: redis.RedisLock = _reuse_lock(connection)

    response_client: client.Redis = lock._get_response_client(connection)

    assert response_client is not connection
    reply_pool: typing.Any = response_client.connection_pool
    assert type(reply_pool) is _SmallBlockingPool
    assert {
        name: getattr(reply_pool, name) for name in redis._POOL_LIMITS
    } == {name: getattr(of_the_class, name) for name in redis._POOL_LIMITS}
    assert _shared_reply_pool(connection) is reply_pool
    lock.release()


#: What a limit of a caller's pool raises when it is read, in the tests
#: of a limit that cannot be read.
_READ_ERRORS: tuple[type[Exception], ...] = (
    RuntimeError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
)


def _refuse_read(
    name: str,
    error: type[Exception],
) -> typing.Callable[[typing.Any], None]:
    """Return what makes a `_GuardedLimits` pool raise for one limit."""
    return lambda pool: pool.refused.update({name: error})


@pytest.mark.parametrize(
    ('name', 'spoil'),
    [
        pytest.param(
            'max_connections',
            lambda pool: delattr(pool, 'max_connections'),
            id='no-limit',
        ),
        pytest.param(
            'timeout',
            lambda pool: delattr(pool, 'timeout'),
            id='no-timeout',
        ),
        pytest.param(
            'queue_class',
            lambda pool: delattr(pool, 'queue_class'),
            id='no-queue-class',
        ),
        pytest.param(
            'max_connections',
            lambda pool: setattr(pool, 'max_connections', 'many'),
            id='limit-is-a-str',
        ),
        pytest.param(
            'max_connections',
            lambda pool: setattr(pool, 'max_connections', 2.5),
            id='limit-is-a-float',
        ),
        pytest.param(
            'max_connections',
            lambda pool: setattr(pool, 'max_connections', None),
            id='limit-is-none',
        ),
        pytest.param(
            'max_connections',
            lambda pool: setattr(pool, 'max_connections', True),
            id='limit-is-a-bool',
        ),
        pytest.param(
            'timeout',
            lambda pool: setattr(pool, 'timeout', 'long'),
            id='timeout-is-a-str',
        ),
        pytest.param(
            'timeout',
            lambda pool: setattr(pool, 'timeout', object()),
            id='timeout-is-an-object',
        ),
        pytest.param(
            'queue_class',
            lambda pool: setattr(pool, 'queue_class', 'fifo'),
            id='queue-class-is-a-str',
        ),
        *[
            pytest.param(
                name,
                _refuse_read(name, error),
                id=f'{name}-raises-{error.__name__}',
            )
            for name in redis._POOL_LIMITS
            for error in _READ_ERRORS
        ],
    ],
)
def test_limit_the_callers_pool_cannot_give_is_the_one_of_the_class(
    name: str,
    spoil: typing.Callable[[typing.Any], None],
) -> None:
    """A limit that is missing, unusable or unreadable is left to the class.

    The caller's pool waits at its limit and has lost one of its three
    limits, holds a value there that no pool could be built with, or
    raises when that limit is read. The reply pool then has what the
    class gives for that one and the caller's for the other two. The
    lock never reads its replies on the caller's command connection
    because of it, and what the read raised never leaves the
    derivation.
    """
    of_the_class: typing.Any = _caller_client(
        _GuardedBlockingPool
    ).connection_pool
    limits: dict[str, typing.Any] = {
        'max_connections': _SMALL_LIMIT * 4,
        'timeout': _REUSE_BUDGET,
        'queue_class': queue.Queue,
    }
    connection: client.Redis = _caller_client(_GuardedBlockingPool, **limits)
    spoil(connection.connection_pool)
    lock: redis.RedisLock = _reuse_lock(connection)

    response_client: client.Redis = lock._get_response_client(connection)

    assert response_client is not connection
    reply_pool: typing.Any = response_client.connection_pool
    assert type(reply_pool) is _GuardedBlockingPool
    limits[name] = getattr(of_the_class, name)
    assert {key: getattr(reply_pool, key) for key in limits} == limits
    lock.release()


@pytest.mark.parametrize(
    ('name', 'error'),
    [
        ('max_connections', RuntimeError),
        ('max_connections', ValueError),
        ('queue_class', KeyError),
    ],
)
def test_limit_that_raises_when_read_fails_no_probe_and_no_fenced_acquire(
    name: str,
    error: type[Exception],
) -> None:
    """What a limit raises when read never comes out of the lock.

    The limit is one redis-py itself reads only when it builds the
    pool, so the caller's pool goes on serving commands. A fenced
    ``acquire`` of a free channel and a ``probe`` of it each derive a
    reply client, and each is served as on 4.4.2, which never read the
    limits of a caller's pool.
    """
    connection: client.Redis = _caller_client(
        _GuardedBlockingPool,
        max_connections=_SMALL_LIMIT * 4,
    )
    typing.cast('typing.Any', connection.connection_pool).refused = {
        name: error
    }
    channel: str = str(random.random())
    lock: redis.RedisLock = redis.RedisLock(
        channel,
        connection=connection,
        thread_sleep_time=0.01,
        unavailable_timeout=_PARK_TIMEOUT,
        fencing=True,
    )
    prober: redis.RedisLock = redis.RedisLock(
        channel,
        connection=connection,
        thread_sleep_time=0.01,
        unavailable_timeout=_PARK_TIMEOUT,
    )
    lock.acquire(timeout=0)
    try:
        assert lock.fence_token is not None
        assert [found.holder_id for found in prober.probe()] == [
            lock.holder_id
        ]
    finally:
        prober.release()
        lock.release()


@pytest.mark.parametrize(
    ('name', 'value'),
    [
        ('max_connections', _SMALL_LIMIT * 8),
        ('timeout', _REUSE_BUDGET),
        ('queue_class', queue.Queue),
    ],
)
def test_limit_changed_on_the_callers_pool_replaces_the_reply_pool(
    name: str,
    value: typing.Any,
) -> None:
    """A reply pool follows a limit the caller assigns to its pool later.

    That is the reply pool of a pool that waits at its limit. redis-py
    has no method to change the limit, the wait or the queue class of a
    pool, so a caller that changes one assigns the attribute. The next
    lock that needs a reply pool then gets a new one built with the
    value the caller's pool has now. The replaced pool is dropped as it
    is and not disconnected, and a lock that already reads on it keeps
    it until its ``release``.
    """
    connection: client.Redis = _caller_client(
        _SmallBlockingPool,
        max_connections=_SMALL_LIMIT * 4,
    )
    first: redis.RedisLock = _reuse_lock(connection)
    first_client: client.Redis = first._get_response_client(connection)
    before: typing.Any = first_client.connection_pool
    assert getattr(before, name) != value

    setattr(connection.connection_pool, name, value)
    second: redis.RedisLock = _reuse_lock(connection)
    after: typing.Any = _reply_pool(second, connection)

    assert after is not before
    assert getattr(after, name) == value
    assert _shared_reply_pool(connection) is after
    assert _reply_pool(_reuse_lock(connection), connection) is after
    assert before.disconnect_calls == []
    assert first._get_response_client(connection) is first_client
    first.release()
    second.release()
