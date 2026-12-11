"""The ping of a fenced confirm is answered by the thread that sent it.

The confirm of a fenced grant publishes a ping on the caller's client
and waits for the reply of its own subscription. When the worker thread
publishes that reply, two threads use the pool of the caller for one
confirm: the answer finds a pool of one empty while the PUBLISH of the
ping is on its way, and the application finds it empty right after the
grant while the PUBLISH of the answer is. So the worker hands the ping
to the thread that waits for the echo, and that thread publishes the
answer after its own PUBLISH has returned.

Every test forces its interleaving on fakeredis. The connections of the
caller's pool report each PUBLISH with the thread that sent it and hold
a reply until another thread has acted, and the lock reports each run of
its public hook with the thread it ran on. Nothing sleeps to get there.
"""

from __future__ import annotations

import _thread
import copy
import json
import logging
import queue
import random
import threading
import time
import typing

import fakeredis
import pytest
from redis import (
    client,
    exceptions as redis_exceptions,
)
from redis.connection import ConnectionPool

from portalocker import exceptions, redis, utils

#: Seconds a held reply or a held frame waits for the other thread. The
#: other thread acts within one read of its subscription, so nothing
#: waits this long while the tests pass.
_GATE_BUDGET: float = 5.0

#: The budget of a confirm that is expected to pass. It returns when
#: the echo arrives, so a slow run keeps the grant and a fast one does
#: not wait.
_CONFIRM_BUDGET: float = 5.0

#: The budget of a confirm that is expected to run out, which is also
#: how long its test takes. Long enough for the confirm to subscribe
#: its reply channel on a slow run, because the ping follows that.
_FAILING_CONFIRM_BUDGET: float = 0.5

#: Seconds a second thread keeps the state lock to see that something
#: does not happen meanwhile, which is also what its test takes.
_ABSENCE_BUDGET: float = 0.2

#: The nonce in the ping of another client.
_FOREIGN_NONCE: str = 'f' * 32

#: In the warning for an error of the hook that the handler of the
#: worker is not given.
_STALE_HOOK_ERROR: str = 'attempt has ended or has no worker thread'


def _wait_for(
    predicate: typing.Callable[[], bool],
    timeout: float = 5.0,
) -> bool:
    """Wait until ``predicate`` holds or ``timeout`` passes.

    For what another thread finishes after the call under test has
    returned. Defined here instead of imported from ``test_redis``,
    because importing that module looks for a live server.
    """
    deadline: float = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.005)
    return predicate()


def _lost(lock: redis.RedisLock) -> bool:
    """Read ``lock.lost`` where mypy does not narrow it for the caller."""
    return lock.lost


def _confirm_state(lock: redis.RedisLock) -> tuple[object, object]:
    """Return what a confirm keeps on the lock while it waits."""
    with lock._state_lock:
        return lock._expected_ping_nonce, lock._ping_handover


def _free_for_a_second_thread(lock: redis.RedisLock) -> bool:
    """Report whether a second thread can take the state lock right now.

    The second thread asks without waiting, so the answer says who has
    the lock at this moment and nothing is held up for it.
    """
    taken: list[bool] = []

    def take() -> None:
        got: bool = lock._state_lock.acquire(blocking=False)
        taken.append(got)
        if got:
            lock._state_lock.release()

    thread: threading.Thread = threading.Thread(target=take)
    thread.start()
    thread.join(_GATE_BUDGET)
    return taken == [True]


def _record(data: object) -> dict[str, typing.Any]:
    """Return the JSON object in ``data``, or an empty one."""
    if not isinstance(data, str):
        return {}
    try:
        record: object = json.loads(data)
    except ValueError:
        return {}
    return record if isinstance(record, dict) else {}


def _is_own_ping(message: dict[str, str]) -> bool:
    """Report whether ``message`` is the ping of a check of the lock.

    Only the ping of a self-check or of a fenced-grant confirm names a
    response channel and carries a nonce, and the pings of the other
    client in these tests carry `_FOREIGN_NONCE`.
    """
    record: dict[str, typing.Any] = _record(message.get('data'))
    return (
        'response_channel' in record
        and 'nonce' in record
        and record['nonce'] != _FOREIGN_NONCE
    )


def _publish_kind(args: tuple[typing.Any, ...]) -> str | None:
    """Name what ``args`` publish, or return `None` for another command."""
    if len(args) != 3 or args[0] != 'PUBLISH':
        return None
    record: dict[str, typing.Any] = _record(args[2])
    if 'response_channel' not in record:
        return 'reply'
    return 'check-ping' if 'nonce' in record else 'probe-ping'


class _Watch:
    """What the threads of one lock do, and what the test holds back.

    Built on the thread that calls ``acquire``, which is how a PUBLISH
    and a hook run of that thread are told from those of the worker.
    """

    def __init__(self) -> None:
        self.acquirer: int = threading.get_ident()
        #: Set once the worker thread is done with the lock's own ping:
        #: it handed it over, answered it, or was refused a connection.
        self.worker_acted: threading.Event = threading.Event()
        #: How many frames with the nonce of the check the worker must
        #: be done with before `worker_acted` is set.
        self.own_frames_to_await: int = 1
        self.own_frames: int = 0
        #: Set once the connection that carried the ping of a check is
        #: back in the pool of the caller.
        self.ping_returned: threading.Event = threading.Event()
        #: Lets go of a reply PUBLISH held on another thread than the
        #: one that calls ``acquire``.
        self.go: threading.Event = threading.Event()
        #: Hold the reply to the ping's PUBLISH until the worker acted.
        self.hold_ping: bool = False
        #: Deliver the ping to the lock once its PUBLISH has returned.
        self.deliver_after_publish: bool = False
        #: Hold the reply to a reply PUBLISH of the worker thread.
        self.hold_worker_reply: bool = False
        #: Lose the ping between the held subscription and the lock.
        self.drop_ping: bool = False
        #: Run on the publishing thread right before the ping is sent.
        self.before_ping: typing.Callable[[], object] | None = None
        #: Run on the publishing thread once the worker acted, before
        #: the PUBLISH of the ping returns.
        self.after_hold: typing.Callable[[], object] | None = None
        #: Run on the worker thread after its first frame with the
        #: nonce of the check.
        self.after_own_frame: (
            typing.Callable[[dict[str, str]], object] | None
        ) = None
        #: Raised on the publishing thread in place of the ping's reply.
        self.ping_error: BaseException | None = None
        #: Run inside the hook for the lock's own ping.
        self.in_hook: typing.Callable[[], object] | None = None
        #: Raised by the hook for the lock's own ping.
        self.hook_error: BaseException | None = None
        #: Run in the handler of the worker when it is called on the
        #: thread that calls ``acquire``, before the stock handler.
        self.in_handler: typing.Callable[[], object] | None = None
        #: Set once the handler of the worker has been called.
        self.handler_entered: threading.Event = threading.Event()
        #: Set by the worker when it enters a round of the self-check.
        self.tick_entered: threading.Event = threading.Event()
        #: Set by the worker when it enters the callback of the
        #: subscription with a frame that is no ping of the lock itself.
        self.other_frame_entered: threading.Event = threading.Event()
        self.publishes: list[tuple[str, int]] = []
        self.hooks: list[tuple[int, dict[str, str]]] = []
        self.handled: list[BaseException] = []
        #: What the handler of the worker left in ``_lost_error``.
        self.recorded: list[BaseException | None] = []
        #: Whether a second thread could take the state lock of the lock
        #: while the handler ran on the thread that calls ``acquire``.
        self.state_lock_free: list[bool] = []
        self.refusals: list[tuple[int, BaseException]] = []
        self.timed_out: int = 0

    def publishers(self, kind: str) -> list[int]:
        """Return the threads that published a frame of ``kind``."""
        return [thread for name, thread in self.publishes if name == kind]

    def hook_threads(self) -> list[int]:
        """Return the thread of every run of the public hook."""
        return [thread for thread, _ in self.hooks]


class _WatchedRedisLock(redis.RedisLock):
    """Reports to a `_Watch` and runs the stock code for the rest."""

    watch: _Watch

    def _on_channel_message(self, message: dict[str, str]) -> None:
        watch: _Watch = self.watch
        own: bool = _is_own_ping(message)
        if own and watch.drop_ping:
            return
        if not own:
            watch.other_frame_entered.set()
        if (
            own
            and watch.deliver_after_publish
            and not watch.ping_returned.wait(_GATE_BUDGET)
        ):
            watch.timed_out += 1
        try:
            super()._on_channel_message(message)
        finally:
            if own:
                watch.own_frames += 1
                if watch.own_frames == 1 and watch.after_own_frame is not None:
                    watch.after_own_frame(message)
                if watch.own_frames >= watch.own_frames_to_await:
                    watch.worker_acted.set()

    def channel_handler(self, message: dict[str, str]) -> None:
        watch: _Watch = self.watch
        watch.hooks.append((threading.get_ident(), message))
        if _is_own_ping(message):
            if watch.in_hook is not None:
                watch.in_hook()
            if watch.hook_error is not None:
                raise watch.hook_error
        super().channel_handler(message)

    def _on_worker_exception(
        self,
        error: BaseException,
        pubsub: client.PubSub,
        worker: client.PubSubWorkerThread,
    ) -> None:
        watch: _Watch = self.watch
        watch.handled.append(error)
        watch.handler_entered.set()
        if threading.get_ident() == watch.acquirer:
            watch.state_lock_free.append(_free_for_a_second_thread(self))
            if watch.in_handler is not None:
                watch.in_handler()
        super()._on_worker_exception(error, pubsub, worker)
        with self._state_lock:
            self.watch.recorded.append(self._lost_error)

    def _self_check_tick(self, held_pubsub: client.PubSub) -> None:
        self.watch.tick_entered.set()
        super()._self_check_tick(held_pubsub)


class _ReleasingRedisLock(_WatchedRedisLock):
    """Replaces the handler of the worker: the stock one, then a release."""

    def _on_worker_exception(
        self,
        error: BaseException,
        pubsub: client.PubSub,
        worker: client.PubSubWorkerThread,
    ) -> None:
        super()._on_worker_exception(error, pubsub, worker)
        self.release()


class _BrokenHandlerRedisLock(_WatchedRedisLock):
    """Replaces the handler of the worker with one that raises."""

    def _on_worker_exception(
        self,
        error: BaseException,
        pubsub: client.PubSub,
        worker: client.PubSubWorkerThread,
    ) -> None:
        self.watch.handled.append(error)
        raise ValueError('the handler broke')


class _OwnReplyRedisLock(_WatchedRedisLock):
    """Replaces the public ping hook, as a subclass could in 4.4.2.

    No ``super()`` call and a reply in the 4.4.2 shape, published on the
    caller's client.
    """

    def channel_handler(self, message: dict[str, str]) -> None:
        self.watch.hooks.append((threading.get_ident(), message))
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


class _WatchedConnection:
    """Connection mixin that reports each PUBLISH and holds some replies.

    A command is sent at once, so the server delivers a ping to the
    held subscription, and the connection stays out of its pool for as
    long as the reply is held. A pool the lock derives from the pool of
    the caller copies the ``watch`` keyword with the rest, and its
    connections never publish.
    """

    def __init__(
        self,
        *args: typing.Any,
        watch: _Watch,
        **kwargs: typing.Any,
    ) -> None:
        self._watch: _Watch = watch
        self._role: str | None = None
        #: Read by the pool of the caller when the connection comes back.
        self.carried_ping: bool = False
        super().__init__(*args, **kwargs)

    def send_command(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        watch: _Watch = self._watch
        kind: str | None = _publish_kind(args)
        if kind is not None:
            thread: int = threading.get_ident()
            watch.publishes.append((kind, thread))
            if kind == 'check-ping':
                self._role = kind
                if watch.before_ping is not None:
                    watch.before_ping()
            elif kind == 'reply' and thread != watch.acquirer:
                self._role = 'worker-reply'
        parent: typing.Any = super()
        parent.send_command(*args, **kwargs)

    def read_response(
        self,
        *args: typing.Any,
        **kwargs: typing.Any,
    ) -> typing.Any:
        watch: _Watch = self._watch
        role: str | None = self._role
        self._role = None
        if role == 'check-ping':
            self.carried_ping = True
            if watch.hold_ping and not watch.worker_acted.wait(_GATE_BUDGET):
                watch.timed_out += 1
            if watch.after_hold is not None:
                watch.after_hold()
        elif role == 'worker-reply' and watch.hold_worker_reply:
            watch.go.wait(_GATE_BUDGET)
        parent: typing.Any = super()
        response: typing.Any = parent.read_response(*args, **kwargs)
        if role == 'check-ping' and watch.ping_error is not None:
            # The reply was read first, so the connection goes back to
            # its pool with nothing unread on it.
            raise watch.ping_error
        return response


def _watched_pool(
    patch: pytest.MonkeyPatch,
    watch: _Watch,
    max_connections: int | None = 1,
    refusal_type: type[
        redis_exceptions.ConnectionError
    ] = redis_exceptions.MaxConnectionsError,
) -> ConnectionPool:
    """Return a stock pool whose connections report to ``watch``.

    The pool decides by itself whether it has a connection. A refusal
    it made is reported once it is made and raised in the class the
    tested release of redis-py raises it in: ``MaxConnectionsError`` on
    redis-py 8 and a plain ``ConnectionError`` on redis-py 5.0.0. The
    arguments are passed on as they come, because the two releases
    differ in them as well.
    """
    stock: ConnectionPool = fakeredis.FakeStrictRedis(
        server=fakeredis.FakeServer(),
        decode_responses=True,
    ).connection_pool
    connection_class: typing.Any = type(
        '_WatchedFakeConnection',
        (_WatchedConnection, stock.connection_class),
        {},
    )
    kwargs: dict[str, typing.Any] = {
        **stock.connection_kwargs,
        'watch': watch,
    }
    if max_connections is not None:
        kwargs['max_connections'] = max_connections
    pool: ConnectionPool = ConnectionPool(
        connection_class=connection_class,
        **kwargs,
    )
    get: typing.Callable[..., typing.Any] = pool.get_connection
    give_back: typing.Callable[..., typing.Any] = pool.release

    def get_connection(*args: typing.Any, **kwargs: typing.Any) -> typing.Any:
        try:
            return get(*args, **kwargs)
        except redis_exceptions.ConnectionError as error:
            refusal: redis_exceptions.ConnectionError = refusal_type(
                'Too many connections'
            )
            watch.refusals.append((threading.get_ident(), refusal))
            watch.worker_acted.set()
            raise refusal from error

    def release(connection: typing.Any) -> None:
        give_back(connection)
        if getattr(connection, 'carried_ping', False):
            connection.carried_ping = False
            watch.ping_returned.set()

    patch.setattr(pool, 'get_connection', get_connection)
    patch.setattr(pool, 'release', release)
    return pool


def _watched_lock(
    pool: ConnectionPool,
    watch: _Watch,
    lock_class: type[_WatchedRedisLock] = _WatchedRedisLock,
    **kwargs: typing.Any,
) -> _WatchedRedisLock:
    """Return a lock on ``pool`` that reports to ``watch``, fenced or not."""
    options: dict[str, typing.Any] = {
        'thread_sleep_time': 0.01,
        'unavailable_timeout': _CONFIRM_BUDGET,
        'fencing': True,
        'interrupt_on_lost': False,
        **kwargs,
    }
    lock: _WatchedRedisLock = lock_class(
        str(random.random()),
        connection=client.Redis(connection_pool=pool),
        **options,
    )
    lock.watch = watch
    return lock


def _other_client(pool: ConnectionPool) -> client.Redis:
    """Return another client of the server behind ``pool``.

    It has a pool of its own, so its commands take nothing from
    ``pool``.
    """
    return fakeredis.FakeStrictRedis(
        server=pool.connection_kwargs['server'],
        decode_responses=True,
    )


def _publish_foreign_ping(pool: ConnectionPool, channel: str) -> None:
    """Publish the ping of another client, with a nonce of its own."""
    _other_client(pool).publish(
        channel,
        json.dumps(
            {
                'message': 'ping',
                'response_channel': f'{channel}-foreign',
                'nonce': _FOREIGN_NONCE,
            }
        ),
    )


def _release_on_another_thread(lock: redis.RedisLock) -> None:
    """Call ``lock.release()`` on a second thread and wait for it."""
    thread: threading.Thread = threading.Thread(target=lock.release)
    thread.start()
    thread.join(_GATE_BUDGET)
    assert not thread.is_alive()


_REFUSALS: dict[str, type[redis_exceptions.ConnectionError]] = {
    'redis-py-8': redis_exceptions.MaxConnectionsError,
    'redis-py-5.0.0': redis_exceptions.ConnectionError,
}


@pytest.mark.parametrize('refusal', list(_REFUSALS))
@pytest.mark.parametrize(
    'interleaving',
    ['ping-read-during-its-publish', 'ping-read-after-its-publish'],
)
def test_fenced_acquire_on_a_pool_of_one_leaves_the_pool_free(
    monkeypatch: pytest.MonkeyPatch,
    interleaving: str,
    refusal: str,
) -> None:
    """One thread publishes the ping and its answer, one after the other.

    In the first interleaving the ping reaches the worker thread while
    the only connection of the pool is still out for the PUBLISH that
    carried it. In the second one the worker reads the ping after that
    PUBLISH has returned, and a reply PUBLISH of the worker is held, so
    a worker that answered would still have the connection out when
    ``acquire`` returns. Either way the free channel is granted, and the
    first command of the application right after the grant gets the
    connection.
    """
    watch: _Watch = _Watch()
    if interleaving == 'ping-read-during-its-publish':
        watch.hold_ping = True
    else:
        watch.deliver_after_publish = True
        watch.hold_worker_reply = True
    pool: ConnectionPool = _watched_pool(
        monkeypatch,
        watch,
        refusal_type=_REFUSALS[refusal],
    )
    lock: _WatchedRedisLock = _watched_lock(pool, watch)
    application: client.Redis = lock.get_connection()

    try:
        lock.acquire(timeout=0)
        assert application.incr('application-counter') == 1
        assert lock.fence_token == 1
        lock.ensure_held()
    finally:
        watch.go.set()
        lock.release()

    assert watch.refusals == []
    assert watch.timed_out == 0
    assert watch.publishers('check-ping') == [watch.acquirer]
    assert watch.publishers('reply') == [watch.acquirer]
    assert watch.hook_threads() == [watch.acquirer]
    # Nothing of the confirm stays behind in the state of the idle lock,
    # which a queue would make impossible to deep-copy.
    assert _confirm_state(lock) == (None, None)
    del lock.watch
    assert copy.deepcopy(lock).holder_id != lock.holder_id


def test_replaced_hook_runs_once_on_the_acquiring_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A subclass that publishes its own reply is covered the same way.

    The hand-over is no part of the public hook, so a replacement that
    never calls ``super()`` runs once for the one ping, on the thread
    that waits for the echo.
    """
    watch: _Watch = _Watch()
    watch.hold_ping = True
    pool: ConnectionPool = _watched_pool(monkeypatch, watch)
    lock: _WatchedRedisLock = _watched_lock(pool, watch, _OwnReplyRedisLock)

    lock.acquire(timeout=0)
    try:
        assert lock.get_connection().incr('application-counter') == 1
        assert lock.fence_token == 1
        lock.ensure_held()
    finally:
        lock.release()

    assert watch.refusals == []
    assert watch.timed_out == 0
    assert watch.hook_threads() == [watch.acquirer]
    assert watch.publishers('reply') == [watch.acquirer]


@pytest.mark.parametrize(
    ('error', 'logged'),
    [
        pytest.param(
            redis_exceptions.MaxConnectionsError('Too many connections'),
            'lost its subscription while waiting',
            id='error-of-the-pool',
        ),
        pytest.param(
            RuntimeError('the hook broke'),
            'worker failed while waiting',
            id='runtime-error',
        ),
    ],
)
def test_error_out_of_the_hook_fails_the_attempt_through_the_handler(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    logged: str,
) -> None:
    """An ordinary error of the hook ends where it ended on the worker.

    The handler of the worker classifies it, logs it as a failed
    attempt and stops the worker, and ``acquire`` reports the attempt
    as not granted. It does so when the hook raised, not when the
    budget of the confirm is gone.
    """
    watch: _Watch = _Watch()
    watch.hold_ping = True
    watch.hook_error = error
    pool: ConnectionPool = _watched_pool(monkeypatch, watch)
    lock: _WatchedRedisLock = _watched_lock(pool, watch)
    started: float = time.monotonic()

    with (
        caplog.at_level(logging.WARNING, logger='portalocker.redis'),
        pytest.raises(exceptions.AlreadyLocked),
    ):
        lock.acquire(timeout=0)

    assert time.monotonic() - started < _CONFIRM_BUDGET
    assert watch.handled == [error]
    assert watch.recorded == [error]
    assert watch.hook_threads() == [watch.acquirer]
    assert watch.publishers('reply') == []
    assert logged in caplog.text
    assert 'did not echo afterwards' in caplog.text
    assert lock.fence_token is None
    assert lock.thread is None
    assert lock.pubsub is None
    assert _confirm_state(lock) == (None, None)


@pytest.mark.parametrize(
    'error',
    [KeyboardInterrupt('interrupted'), SystemExit('exiting')],
    ids=['keyboard-interrupt', 'system-exit'],
)
def test_interrupt_out_of_the_hook_leaves_acquire(
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
) -> None:
    """An interrupt inside the hook is no failed attempt.

    The hook runs on the thread that called ``acquire``, which is where
    Ctrl-C lands. It leaves ``acquire`` as an interrupt anywhere else
    in the confirm does: the token is cleared, the subscription is torn
    down with its worker, and the handler of the worker is not asked.
    """
    watch: _Watch = _Watch()
    watch.hold_ping = True
    watch.hook_error = error
    pool: ConnectionPool = _watched_pool(monkeypatch, watch)
    lock: _WatchedRedisLock = _watched_lock(pool, watch)

    with pytest.raises(type(error)) as caught:
        lock.acquire(timeout=0)

    assert caught.value is error
    assert watch.handled == []
    assert watch.hook_threads() == [watch.acquirer]
    assert lock.fence_token is None
    assert lock.thread is None
    assert lock.pubsub is None
    assert lock.get_connection().pubsub_numsub(lock.channel) == [
        (lock.channel, 0)
    ]
    assert _confirm_state(lock) == (None, None)


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """Return the records of the lock at warning level and above."""
    return [
        record
        for record in caplog.records
        if record.name == 'portalocker.redis'
        and record.levelno >= logging.WARNING
    ]


def _logged_error(record: logging.LogRecord) -> BaseException | None:
    """Return the exception whose traceback ``record`` carries, if any."""
    info: typing.Any = record.exc_info
    error: BaseException | None = info[1] if isinstance(info, tuple) else None
    return error


def test_handler_of_a_hook_error_runs_without_the_state_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The handler is called with the state lock free.

    The thread that calls ``acquire`` hands the error to the handler of
    the worker as the worker did, with no lock of the lock held. A
    handler may release the lock, and a release joins the worker, which
    takes the state lock on its own.
    """
    watch: _Watch = _Watch()
    watch.hold_ping = True
    error: RuntimeError = RuntimeError('the hook broke')
    watch.hook_error = error
    pool: ConnectionPool = _watched_pool(monkeypatch, watch)
    lock: _WatchedRedisLock = _watched_lock(pool, watch)

    with pytest.raises(exceptions.AlreadyLocked):
        lock.acquire(timeout=0)

    assert watch.handled == [error]
    assert watch.state_lock_free == [True]


def test_attempt_of_a_hook_error_is_checked_under_the_state_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whose error it is, is decided with the state lock held.

    A second thread has the state lock when the hook raises, and keeps
    it for a moment. The thread whose hook raised waits for that lock
    before it looks at the worker of the lock, so the handler is not
    called meanwhile. It is called once the lock is free.
    """
    watch: _Watch = _Watch()
    watch.hold_ping = True
    error: RuntimeError = RuntimeError('the hook broke')
    watch.hook_error = error
    pool: ConnectionPool = _watched_pool(monkeypatch, watch)
    lock: _WatchedRedisLock = _watched_lock(pool, watch)
    has_the_lock: threading.Event = threading.Event()
    called_meanwhile: list[bool] = []

    def hold_the_state_lock() -> None:
        with lock._state_lock:
            has_the_lock.set()
            called_meanwhile.append(
                watch.handler_entered.wait(_ABSENCE_BUDGET)
            )

    holder: threading.Thread = threading.Thread(target=hold_the_state_lock)

    def let_a_second_thread_take_the_state_lock() -> None:
        holder.start()
        if not has_the_lock.wait(_GATE_BUDGET):
            watch.timed_out += 1

    watch.in_hook = let_a_second_thread_take_the_state_lock

    with pytest.raises(exceptions.AlreadyLocked):
        lock.acquire(timeout=0)

    holder.join(_GATE_BUDGET)
    assert not holder.is_alive()
    assert watch.timed_out == 0
    assert called_meanwhile == [False]
    assert watch.handled == [error]


def _acquire_on_a_thread_of_its_own(lock: _WatchedRedisLock) -> list[object]:
    """Call ``lock.acquire(timeout=0)`` on a second thread and wait for it.

    Returns what the call returned or raised, and nothing when it did
    not come back within the gate budget. A test of a call that may
    hang so fails on an assert, and the thread is a daemon that does
    not keep the interpreter.
    """
    outcome: list[object] = []

    def acquire() -> None:
        # The thread that acquires is the one the watch tells apart.
        lock.watch.acquirer = threading.get_ident()
        try:
            outcome.append(lock.acquire(timeout=0))
        except BaseException as error:  # noqa: BLE001
            outcome.append(error)

    thread: threading.Thread = threading.Thread(target=acquire, daemon=True)
    thread.start()
    thread.join(_GATE_BUDGET)
    return outcome


@pytest.mark.parametrize(
    'wanted_for',
    ['a-round-of-the-self-check', 'a-ping-with-a-nonce'],
)
def test_handler_that_releases_is_not_held_up_by_the_worker(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    wanted_for: str,
) -> None:
    """A replaced handler can release the lock on the acquiring thread.

    A subclass calls the stock handler of the worker and then
    ``release``, which joins the worker. The worker has entered the
    code that takes the state lock by then: for a round of the
    self-check of a lock with ``self_check_interval``, or for the ping
    of another client that carries a nonce while the confirm is in
    flight. A handler that was
    called with the state lock held would wait for a worker that waits
    for that lock, and ``acquire`` would never return. It returns with
    the failed attempt, as it did while the worker called the handler.
    """
    watch: _Watch = _Watch()
    watch.hold_ping = True
    error: RuntimeError = RuntimeError('the hook broke')
    watch.hook_error = error
    pool: ConnectionPool = _watched_pool(
        monkeypatch,
        watch,
        max_connections=None,
    )
    options: dict[str, typing.Any] = {}
    wanted: threading.Event = watch.other_frame_entered
    if wanted_for == 'a-round-of-the-self-check':
        options['self_check_interval'] = 5.0
        wanted = watch.tick_entered
    lock: _WatchedRedisLock = _watched_lock(
        pool,
        watch,
        _ReleasingRedisLock,
        **options,
    )

    def let_the_worker_want_the_state_lock() -> None:
        wanted.clear()
        if wanted is watch.other_frame_entered:
            _publish_foreign_ping(pool, lock.channel)
        if not wanted.wait(_GATE_BUDGET):
            watch.timed_out += 1

    watch.in_handler = let_the_worker_want_the_state_lock

    with caplog.at_level(logging.WARNING, logger='portalocker.redis'):
        outcome: list[object] = _acquire_on_a_thread_of_its_own(lock)

    assert watch.timed_out == 0
    assert len(outcome) == 1
    assert isinstance(outcome[0], exceptions.AlreadyLocked)
    assert watch.handled == [error]
    logged: list[logging.LogRecord] = _warnings(caplog)
    assert len(logged) == 1
    assert 'worker failed while waiting' in logged[0].getMessage()
    assert _logged_error(logged[0]) is error
    assert lock._lock_state is redis._LockState.IDLE
    assert lock.fence_token is None
    assert lock.thread is None
    assert lock.pubsub is None
    assert _other_client(pool).pubsub_numsub(lock.channel) == [
        (lock.channel, 0)
    ]
    assert _confirm_state(lock) == (None, None)


def test_error_out_of_a_replaced_handler_leaves_acquire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replaced handler that raises does so on the acquiring thread.

    While the worker called the handler, its error stayed on the worker
    thread and the attempt failed when the budget of the confirm was
    gone. The handler is now called on the thread that calls
    ``acquire``, so its error leaves ``acquire`` at once, with the
    error of the hook as its context. The rollback of ``acquire`` runs
    first: the lock is idle, without a worker and without a subscriber.
    """
    watch: _Watch = _Watch()
    watch.hold_ping = True
    error: RuntimeError = RuntimeError('the hook broke')
    watch.hook_error = error
    pool: ConnectionPool = _watched_pool(monkeypatch, watch)
    lock: _WatchedRedisLock = _watched_lock(
        pool,
        watch,
        _BrokenHandlerRedisLock,
    )

    with pytest.raises(ValueError, match='the handler broke') as caught:
        lock.acquire(timeout=0)

    assert caught.value.__context__ is error
    assert watch.handled == [error]
    assert lock._lock_state is redis._LockState.IDLE
    assert lock.fence_token is None
    assert lock.thread is None
    assert lock.pubsub is None
    assert lock.get_connection().pubsub_numsub(lock.channel) == [
        (lock.channel, 0)
    ]
    assert _confirm_state(lock) == (None, None)


def test_error_out_of_the_hook_after_a_release_is_logged_and_recorded_nowhere(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A second thread released the lock while the hook ran.

    The release has taken the worker off the lock by the time the hook
    raises, so the attempt of that error is over. The handler of the
    worker is not called for it, because what the handler records would
    be found by whatever attempt comes next. The error is logged with
    its traceback, in one line. The attempt ends as one that was
    released, nothing hangs, and the lock is free for the next attempt.
    """
    watch: _Watch = _Watch()
    watch.hold_ping = True
    error: RuntimeError = RuntimeError('the hook broke')
    watch.hook_error = error
    pool: ConnectionPool = _watched_pool(monkeypatch, watch)
    lock: _WatchedRedisLock = _watched_lock(pool, watch)
    left_behind: list[BaseException | None] = []

    def release_and_look() -> None:
        _release_on_another_thread(lock)
        left_behind.append(lock._lost_error)

    watch.in_hook = release_and_look

    with (
        caplog.at_level(logging.WARNING, logger='portalocker.redis'),
        pytest.raises(exceptions.AlreadyLocked),
    ):
        lock.acquire(timeout=0)

    assert watch.handled == []
    logged: list[logging.LogRecord] = _warnings(caplog)
    assert len(logged) == 1
    assert logged[0].levelno == logging.WARNING
    assert _STALE_HOOK_ERROR in logged[0].getMessage()
    assert _logged_error(logged[0]) is error
    assert watch.hook_threads() == [watch.acquirer]
    assert left_behind == [None]
    assert lock._lost_error is None
    assert not _lost(lock)
    assert lock.fence_token is None
    assert lock.thread is None
    assert _confirm_state(lock) == (None, None)

    watch.in_hook = None
    watch.hook_error = None
    lock.acquire(timeout=0)
    try:
        assert lock.fence_token == 2
    finally:
        lock.release()


@pytest.mark.parametrize(
    'interrupt_on_lost',
    [False, True],
    ids=['no-interrupt-on-lost', 'interrupt-on-lost'],
)
def test_error_out_of_the_hook_after_a_re_acquire_is_no_loss_of_the_new_hold(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    interrupt_on_lost: bool,
) -> None:
    """A second thread released and acquired again while the hook ran.

    When the hook raises, the lock is held by the second thread, with
    a worker and a token of its own. The error belongs to an attempt
    that is over, so it is no loss of that hold: the handler of the
    worker is not called, ``on_lost`` does not fire, nothing interrupts
    the main thread and nothing is logged as an error. The error is
    logged as a warning with its traceback.

    The first attempt then ends as abandoned, and its teardown takes
    the subscription of the second thread down with it, so the lock is
    idle in the end. On d26c6f7 the hold of the second thread survives
    this interleaving: the hook ran on the worker, the release of the
    second thread joined that worker, and the second thread acquired
    after the first attempt was over. The teardown itself is the one of
    d26c6f7, which takes the new hold down as well when the second
    thread gets in right before the ping of the confirm is published,
    and it is left as it is here.
    """
    interrupts: list[bool] = []
    monkeypatch.setattr(
        _thread, 'interrupt_main', lambda: interrupts.append(True)
    )
    watch: _Watch = _Watch()
    watch.hold_ping = True
    error: RuntimeError = RuntimeError('the hook broke')
    pool: ConnectionPool = _watched_pool(
        monkeypatch,
        watch,
        max_connections=None,
    )
    losses: list[redis.RedisLock] = []
    lock: _WatchedRedisLock = _watched_lock(
        pool,
        watch,
        interrupt_on_lost=interrupt_on_lost,
        on_lost=losses.append,
    )
    second: list[object] = []
    at_the_raise: list[tuple[bool, object, int | None, bool]] = []

    def release_and_acquire() -> None:
        try:
            lock.release()
            lock.acquire(timeout=0)
        except BaseException as raised:  # noqa: BLE001
            second.append(raised)
        else:
            second.append(lock.fence_token)

    def let_a_second_thread_in_and_break() -> None:
        # Once. The confirm of the second thread runs the stock hook.
        watch.in_hook = None
        thread: threading.Thread = threading.Thread(target=release_and_acquire)
        thread.start()
        thread.join(_GATE_BUDGET)
        at_the_raise.append(
            (
                thread.is_alive(),
                lock._lock_state,
                lock.fence_token,
                _lost(lock),
            )
        )
        raise error

    watch.in_hook = let_a_second_thread_in_and_break

    with (
        caplog.at_level(logging.WARNING, logger='portalocker.redis'),
        pytest.raises(exceptions.AlreadyLocked),
    ):
        lock.acquire(timeout=0)

    assert second == [2]
    assert at_the_raise == [(False, redis._LockState.HELD, 2, False)]
    assert watch.handled == []
    assert losses == []
    assert interrupts == []
    logged: list[logging.LogRecord] = _warnings(caplog)
    assert len(logged) == 1
    assert logged[0].levelno == logging.WARNING
    assert _STALE_HOOK_ERROR in logged[0].getMessage()
    assert _logged_error(logged[0]) is error
    assert lock._lost_error is None
    assert not _lost(lock)
    # The abandoned first attempt tears the new hold down. On d26c6f7
    # the lock is held with token 2 here, because the second thread
    # got in after the first attempt had ended.
    assert lock._lock_state is redis._LockState.IDLE
    assert lock.fence_token is None
    assert lock.thread is None
    assert _confirm_state(lock) == (None, None)


def test_error_out_of_the_hook_without_a_worker_is_logged(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An error of the hook is never dropped, with or without a worker.

    The attempt is still running and the lock has no worker thread to
    hand to the handler, which no path of the lock itself leaves behind.
    The error is logged with its traceback all the same, and the
    attempt fails.
    """
    watch: _Watch = _Watch()
    watch.hold_ping = True
    error: RuntimeError = RuntimeError('the hook broke')
    watch.hook_error = error
    pool: ConnectionPool = _watched_pool(monkeypatch, watch)
    lock: _WatchedRedisLock = _watched_lock(pool, watch)
    workers: list[typing.Any] = []

    def take_the_worker_away() -> None:
        workers.append(lock.thread)
        lock.thread = None

    def give_the_worker_back() -> None:
        lock.thread = workers[0]

    # Away before the waiting thread looks for it, and back before the
    # teardown of the failed attempt has to stop it.
    watch.after_hold = take_the_worker_away
    watch.in_hook = give_the_worker_back

    with (
        caplog.at_level(logging.WARNING, logger='portalocker.redis'),
        pytest.raises(exceptions.AlreadyLocked),
    ):
        lock.acquire(timeout=0)

    assert watch.handled == []
    logged: list[logging.LogRecord] = _warnings(caplog)
    assert len(logged) == 2
    assert _STALE_HOOK_ERROR in logged[0].getMessage()
    assert _logged_error(logged[0]) is error
    assert 'did not echo afterwards' in logged[1].getMessage()
    assert watch.hook_threads() == [watch.acquirer]
    assert lock.fence_token is None
    assert lock.thread is None
    assert not workers[0].is_alive()
    assert _confirm_state(lock) == (None, None)


def test_release_between_hand_over_and_hook_runs_no_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ping handed over to an attempt that ended is not answered.

    The worker has handed the ping over when a second thread releases
    the lock, before the PUBLISH of the ping returns. The waiting
    thread finds the attempt over and runs no hook for it. Nothing
    hangs and nothing of the confirm is left on the lock.
    """
    watch: _Watch = _Watch()
    watch.hold_ping = True
    pool: ConnectionPool = _watched_pool(monkeypatch, watch)
    lock: _WatchedRedisLock = _watched_lock(pool, watch)
    watch.after_hold = lambda: _release_on_another_thread(lock)

    with pytest.raises(exceptions.AlreadyLocked):
        lock.acquire(timeout=0)

    assert watch.own_frames == 1
    assert watch.hooks == []
    assert watch.handled == []
    assert watch.publishers('reply') == []
    assert watch.timed_out == 0
    assert lock.fence_token is None
    assert _confirm_state(lock) == (None, None)

    watch.after_hold = None
    lock.acquire(timeout=0)
    try:
        assert watch.hook_threads() == [watch.acquirer]
        assert lock.fence_token == 2
    finally:
        lock.release()


@pytest.mark.parametrize(
    'error',
    [
        KeyboardInterrupt('interrupted'),
        redis_exceptions.ResponseError('the publish broke'),
    ],
    ids=['keyboard-interrupt', 'response-error'],
)
def test_error_of_the_ping_publish_after_the_hand_over_runs_no_hook(
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
) -> None:
    """An error between the hand-over and the hook leaves nothing behind.

    The worker has handed the ping over when the PUBLISH of the ping
    raises on the waiting thread. The error leaves ``acquire`` as it
    did before, with no token, no hook run for the ping that was handed
    over, no subscription and nothing of the confirm on the lock.
    """
    watch: _Watch = _Watch()
    watch.hold_ping = True
    watch.ping_error = error
    pool: ConnectionPool = _watched_pool(monkeypatch, watch)
    lock: _WatchedRedisLock = _watched_lock(pool, watch)

    with pytest.raises(type(error)) as caught:
        lock.acquire(timeout=0)

    assert caught.value is error
    assert watch.own_frames == 1
    assert watch.hooks == []
    assert watch.handled == []
    assert watch.timed_out == 0
    assert lock.fence_token is None
    assert lock.thread is None
    assert lock.pubsub is None
    assert _confirm_state(lock) == (None, None)

    watch.ping_error = None
    lock.acquire(timeout=0)
    try:
        assert watch.hook_threads() == [watch.acquirer]
        assert lock.fence_token == 2
    finally:
        lock.release()


def test_ping_the_subscription_never_delivered_gets_no_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The waiting thread answers only a ping the worker handed over.

    The ping is published and never reaches the lock through the held
    subscription. The thread that published it knows its content, and
    publishes no answer for it all the same: the hook runs for nothing,
    no reply is published, the record of the nonce stays empty and the
    confirm runs out of its budget without a grant.
    """
    watch: _Watch = _Watch()
    watch.drop_ping = True
    pool: ConnectionPool = _watched_pool(monkeypatch, watch)
    lock: _WatchedRedisLock = _watched_lock(
        pool,
        watch,
        unavailable_timeout=_FAILING_CONFIRM_BUDGET,
    )

    with pytest.raises(exceptions.AlreadyLocked):
        lock.acquire(timeout=0)

    assert watch.publishers('check-ping') == [watch.acquirer]
    assert watch.publishers('reply') == []
    assert watch.hooks == []
    assert lock._seen_ping_nonce is None
    assert lock.fence_token is None
    assert _confirm_state(lock) == (None, None)


class _SilentRedisLock(_WatchedRedisLock):
    """Replaces the public ping hook with one that answers nothing."""

    def channel_handler(self, message: dict[str, str]) -> None:
        self.watch.hooks.append((threading.get_ident(), message))


def test_hook_that_publishes_no_reply_gets_no_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Running the hook is not the echo: the reply still has to arrive.

    The hook runs on the waiting thread and returns without a reply.
    The confirm then waits for the echo as it did before, on the reply
    channel, and gives the attempt up when its budget is gone.
    """
    watch: _Watch = _Watch()
    watch.hold_ping = True
    pool: ConnectionPool = _watched_pool(monkeypatch, watch)
    lock: _WatchedRedisLock = _watched_lock(
        pool,
        watch,
        _SilentRedisLock,
        unavailable_timeout=_FAILING_CONFIRM_BUDGET,
    )
    started: float = time.monotonic()

    with pytest.raises(exceptions.AlreadyLocked):
        lock.acquire(timeout=0)

    assert time.monotonic() - started >= _FAILING_CONFIRM_BUDGET
    assert watch.hook_threads() == [watch.acquirer]
    assert watch.publishers('reply') == []
    assert watch.handled == []
    assert lock.fence_token is None
    assert _confirm_state(lock) == (None, None)


@pytest.mark.parametrize('fencing', [False, True], ids=['plain', 'fenced'])
def test_self_check_on_a_pool_of_one_is_answered_by_the_worker(
    monkeypatch: pytest.MonkeyPatch,
    fencing: bool,
) -> None:
    """A self-check publishes and answers on the worker thread, as before.

    The thread that waits for the echo of a self-check is the one that
    reads the held subscription, so there is nobody to hand the ping
    to: the worker runs the hook itself and the check passes.
    """
    watch: _Watch = _Watch()
    pool: ConnectionPool = _watched_pool(monkeypatch, watch)
    lock: _WatchedRedisLock = _watched_lock(
        pool,
        watch,
        fencing=fencing,
        self_check_interval=_CONFIRM_BUDGET,
    )
    watch.hold_ping = fencing

    lock.acquire(timeout=0)
    try:
        watch.hold_ping = False
        confirms: int = len(watch.hooks)
        assert confirms == int(fencing)
        with lock._state_lock:
            lock._next_self_check = 0.0
        assert _wait_for(
            lambda: lock._next_self_check > 0.0 or lock.lost,
            _CONFIRM_BUDGET * 2,
        )
        assert not _lost(lock)
        assert len(watch.hooks) == confirms + 1
        assert watch.hook_threads()[-1] != watch.acquirer
        assert watch.publishers('check-ping')[-1] != watch.acquirer
        assert watch.publishers('reply')[-1] != watch.acquirer
        assert watch.refusals == []
        assert watch.timed_out == 0
    finally:
        lock.release()


def test_second_frame_with_the_nonce_is_answered_by_the_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A copy of the ping gets the hook once, like any other message.

    Another client publishes the frame of the confirm's ping again
    while the confirm waits. The first frame was handed over, and one
    ping is handed over once, so the worker answers the copy itself at
    once. The hook runs once per message: for the copy on the worker
    and for the ping on the waiting thread.
    """
    watch: _Watch = _Watch()
    watch.hold_ping = True
    watch.own_frames_to_await = 2
    pool: ConnectionPool = _watched_pool(
        monkeypatch,
        watch,
        max_connections=None,
    )
    lock: _WatchedRedisLock = _watched_lock(pool, watch)
    watch.after_own_frame = lambda message: _other_client(pool).publish(
        lock.channel,
        message['data'],
    )

    lock.acquire(timeout=0)
    try:
        assert lock.fence_token == 1
        lock.ensure_held()
    finally:
        lock.release()

    assert watch.timed_out == 0
    assert watch.own_frames == 2
    assert len(watch.hooks) == 2
    worker_run: tuple[int, dict[str, str]] = watch.hooks[0]
    waiting_run: tuple[int, dict[str, str]] = watch.hooks[1]
    assert worker_run[0] != watch.acquirer
    assert waiting_run[0] == watch.acquirer
    assert worker_run[1] is not waiting_run[1]
    assert worker_run[1]['data'] == waiting_run[1]['data']


def test_foreign_ping_during_a_confirm_is_answered_by_the_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the ping of the confirm in flight is handed over.

    The ping of another client, with a nonce of its own, is delivered
    ahead of the confirm's. The worker answers it at once on a pool
    with room, and the confirm is granted through the hand-over of its
    own ping.
    """
    watch: _Watch = _Watch()
    watch.hold_ping = True
    pool: ConnectionPool = _watched_pool(
        monkeypatch,
        watch,
        max_connections=None,
    )
    lock: _WatchedRedisLock = _watched_lock(pool, watch)
    watch.before_ping = lambda: _publish_foreign_ping(pool, lock.channel)

    lock.acquire(timeout=0)
    try:
        assert lock.fence_token == 1
        lock.ensure_held()
    finally:
        lock.release()

    assert watch.timed_out == 0
    assert len(watch.hooks) == 2
    assert watch.hooks[0][0] != watch.acquirer
    assert not _is_own_ping(watch.hooks[0][1])
    assert watch.hooks[1][0] == watch.acquirer
    assert _is_own_ping(watch.hooks[1][1])


def test_worker_answers_another_ping_while_the_waiting_thread_runs_the_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The worker goes back to reading as soon as it handed the ping over.

    The hook for the confirm's own ping is still running on the waiting
    thread when another client pings the channel. The worker answers
    that ping before the hook returns, so a prober never finds the
    holder silent for the length of a confirm.
    """
    watch: _Watch = _Watch()
    watch.hold_ping = True
    pool: ConnectionPool = _watched_pool(
        monkeypatch,
        watch,
        max_connections=None,
    )
    lock: _WatchedRedisLock = _watched_lock(pool, watch)
    answered_inside_the_hook: list[bool] = []

    def in_hook() -> None:
        _publish_foreign_ping(pool, lock.channel)
        answered_inside_the_hook.append(
            _wait_for(lambda: len(watch.hooks) == 2, _GATE_BUDGET)
        )

    watch.in_hook = in_hook

    lock.acquire(timeout=0)
    try:
        assert lock.fence_token == 1
        lock.ensure_held()
    finally:
        lock.release()

    assert answered_inside_the_hook == [True]
    assert watch.timed_out == 0
    assert watch.hooks[0][0] == watch.acquirer
    assert _is_own_ping(watch.hooks[0][1])
    assert watch.hooks[1][0] != watch.acquirer
    assert not _is_own_ping(watch.hooks[1][1])


def test_foreign_ping_during_a_confirm_on_a_pool_of_one_fails_the_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ping of another client gets no hand-over and no second try.

    It is delivered ahead of the confirm's ping while the publisher has
    the only connection out. The worker answers it at once, the pool
    refuses, and the attempt fails over that error in the handler of
    the worker, as it did before the hand-over existed.
    """
    watch: _Watch = _Watch()
    watch.hold_ping = True
    pool: ConnectionPool = _watched_pool(monkeypatch, watch)
    lock: _WatchedRedisLock = _watched_lock(
        pool,
        watch,
        unavailable_timeout=_FAILING_CONFIRM_BUDGET,
    )
    watch.before_ping = lambda: _publish_foreign_ping(pool, lock.channel)

    with pytest.raises(exceptions.AlreadyLocked):
        lock.acquire(timeout=0)

    assert watch.timed_out == 0
    assert len(watch.refusals) == 1
    assert watch.refusals[0][0] != watch.acquirer
    assert watch.handled == [watch.refusals[0][1]]
    assert len(watch.hooks) == 1
    assert watch.hooks[0][0] != watch.acquirer
    assert not _is_own_ping(watch.hooks[0][1])
    assert lock.fence_token is None


@pytest.mark.parametrize('fencing', [False, True], ids=['plain', 'fenced'])
def test_foreign_ping_on_a_full_pool_loses_the_hold_as_on_4_4_2(
    monkeypatch: pytest.MonkeyPatch,
    fencing: bool,
) -> None:
    """A held lock whose pool is full answers nobody, as on 4.4.2.

    The lock is held, and the application has the only connection of
    the pool out for a subscription of its own. The answer to another
    client's ping finds the pool full, the error reaches the handler of
    the worker, and the hold is lost with that error.
    """
    watch: _Watch = _Watch()
    watch.hold_ping = fencing
    pool: ConnectionPool = _watched_pool(monkeypatch, watch)
    lock: _WatchedRedisLock = _watched_lock(pool, watch, fencing=fencing)

    lock.acquire(timeout=0)
    try:
        assert watch.refusals == []
        application: client.PubSub = lock._get_pubsub(lock.get_connection())
        application.subscribe(f'{lock.channel}-application')
        try:
            _publish_foreign_ping(pool, lock.channel)
            assert _wait_for(lambda: _lost(lock))
        finally:
            application.close()
        assert len(watch.refusals) == 1
        assert watch.refusals[0][0] != watch.acquirer
        assert lock._lost_error is watch.refusals[0][1]
    finally:
        lock.release()


def test_forked_child_drops_a_hand_over_in_flight() -> None:
    """A fork during a confirm leaves the child no hand-over."""
    lock: redis.RedisLock = redis.RedisLock(str(random.random()))
    handover: queue.SimpleQueue[dict[str, str]] = queue.SimpleQueue()
    handover.put({'data': 'the ping of the parent'})
    lock._ping_handover = handover

    utils._reinit_state_locks_after_fork()

    assert _confirm_state(lock)[1] is None
    assert copy.deepcopy(lock).holder_id != lock.holder_id


def test_copy_of_a_lock_gets_no_hand_over() -> None:
    """A copy is an idle holder of its own, with no confirm in flight."""
    lock: redis.RedisLock = redis.RedisLock(str(random.random()))
    lock._ping_handover = queue.SimpleQueue()

    twin: redis.RedisLock = copy.copy(lock)

    assert _confirm_state(twin)[1] is None
    assert _confirm_state(lock)[1] is not None
