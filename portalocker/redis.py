# Several redis-py methods (`pubsub`, `unsubscribe`, `client_list`, ...) are
# unannotated or take untyped `**kwargs`, so their types are (partially)
# unknown to pyright.
# pyright: reportUnknownMemberType=false
"""Distributed locking through Redis pubsub instead of expiring keys.

The usual way to build a Redis lock is a key with a time to live: the
holder writes ``SET <name> <token> NX PX <ttl>`` and keeps refreshing it.
When a holder crashes or stops refreshing the key, every other process
waits out the remaining TTL. A lost connection does not establish whether
the holder has stopped running. Shortening the TTL narrows that window
but risks a slow holder losing a lock it still believes it owns.

`RedisLock` keeps the lock in a *subscription* rather than in a key. A
holder subscribes to the lock channel and a background thread keeps
reading from it, so ownership is a property of a live connection. Redis
releases ownership when it removes the subscription, without waiting for
a key to expire. A clean release normally closes the connection promptly,
but detecting a crash or network partition can take time. There is no
lease to refresh, though connection health checks and optional self-checks
still generate traffic. Each lock attempt asks the channel who is there.

Asking is a ping/pong on the channel itself::

    acquire()
      |
      +- subscribe to the channel, naming the connection `client_name`
      +- count subscribers; being the only one means the lock is free
      +- otherwise publish a ping carrying a private response channel,
      |  which every subscriber answers with a record of its holder id
      |  and its current mode (see `RedisLockHolder`)
      +- decide (see `RedisLock._resolve_lock_holders`):
           compatible holders     -> join them, the lock is held
           foreign elected writer -> defer to it, back off and retry
           elected, no readers    -> take the lock exclusively
           anything else          -> unsubscribe and retry
      +- confirm a promotion (writers only, see
         `RedisLock._confirm_exclusive_promotion`): with the new
         exclusive record visible, count and probe once more. A rival
         that promoted on an equally stale view is resolved by holder
         id and the loser demotes

Shared readers hold the lock together, an exclusive writer holds it
alone. There is no coordinator and no lock to take before taking the
lock, so competing writers agree on a single winner by sorting the
pending holder ids they all saw. See `RedisLock._writer_is_elected`.
Subscribers that Redis still counts can stop answering without their
processes having crashed. Contended acquisition attempts can reap these
unresponsive subscriptions by killing their connections.

Redis and the holder can observe a connection failure at different times.
Since 4.2.0 the holder records loss when its subscription worker detects
a connection error or a failed self-check. The subscription lives on a
dedicated connection that never reconnects: a resurrected subscription
would be a silent re-acquisition that skipped the election. Once the
worker records loss, `RedisLock.ensure_held` raises
:exc:`~portalocker.exceptions.LockLostError`, the ``with`` block exit raises
it too if the body finished cleanly, and an ``on_lost`` callback fires on
the reader thread. By default, a loss also requests a main-thread
``KeyboardInterrupt`` (``interrupt_on_lost``, opt-in from 5.0.0 onwards).
That interruption is best-effort. `RedisLock.ensure_held` checks local
recorded state without contacting Redis, so it cannot detect a partition
the worker has not observed. Caveats that follow from this design:

- When ``socket_timeout`` is set, a read exceeding it raises
  ``TimeoutError`` and counts as a loss. Slow links can produce false
  loss reports.
- The zero-reconnect policy is applied on a RESP2 connection because
  RESP3 maintenance notifications carry their own reconnect path that
  bypasses the retry policy. Callers who need RESP3 on the subscription
  must supply ``subscription_connection_factory`` and disable
  maintenance notifications themselves.
- A holder running portalocker 4.1 or older still resubscribes silently
  after a kill, so the loss guarantee only covers channels where every
  participant runs 4.2 or later.
- A half-open connection may deliver neither a TCP reset nor data. Its
  failure can remain undetected until traffic or transport timeouts
  reveal it. With ``health_check_interval=0`` (redis-py's default for a
  connection you supply yourself), there are no periodic health-check
  pings. A nonzero interval creates traffic but does not itself impose
  a deadline for every kind of partition. The opt-in
  ``self_check_interval`` enables an application-level check: the holder
  periodically pings itself through its channel and records loss if
  the echo misses its deadline (see `RedisLockSelfCheckError`).
- After revocation, a new holder can acquire while the old holder still
  runs. Observing loss and stopping application work are separate steps,
  and neither happens atomically with a write to your resource. The
  opt-in ``fencing`` parameter gives every exclusive grant a token
  (`RedisLock.fence_token`). To reject stale writes, the resource itself
  must check that token.

``health_check_interval`` is part of `RedisLock.DEFAULT_REDIS_KWARGS` and
defaults to ten seconds. If you supply a connection directly, that
connection's settings apply instead. Health checks generate periodic
traffic, but Redis and the holder can still detect a failure at different
times.

Example:
    >>> import fakeredis
    >>> import portalocker
    >>> connection = fakeredis.FakeStrictRedis(
    ...     server=fakeredis.FakeServer(), decode_responses=True
    ... )
    >>> lock = portalocker.RedisLock('some_channel', connection=connection)
    >>> with lock:
    ...     print('do something here')
    do something here
"""

from __future__ import annotations

import _thread
import contextlib
import copy
import copyreg
import enum
import functools
import json
import logging
import os
import queue
import random
import re
import threading
import time
import typing
import uuid
import warnings
import weakref

import redis.backoff
import redis.client
import redis.connection
import redis.retry

# Aliased instead of `import redis.exceptions`: the single-file build
# (`python -m portalocker combine`, see `__main__._clean_line`) strips
# the qualifier of every inlined portalocker module from the output,
# and portalocker has its own `exceptions` module, so a literal
# reference to `AuthorizationError` qualified with the dotted module
# path would be rewritten to `redis.AuthorizationError`, which only
# exists for the few classes redis re-exports at top level. The
# `redis_exceptions` alias is a single word to that regex and survives
# combining unchanged.
from redis import exceptions as redis_exceptions

from . import constants, exceptions, utils

logger = logging.getLogger(__name__)

#: Seconds a probe waits for the other subscribers to answer before the
#: silent ones are treated as crashed and their connections are killed.
DEFAULT_UNAVAILABLE_TIMEOUT = 1
#: Seconds the keep-alive thread sleeps between reads. It doubles as the
#: fallback retry interval when `check_interval` is zero or negative.
DEFAULT_THREAD_SLEEP_TIME = 0.1
#: Version stamped into every holder record. A reply that does not carry
#: exactly this version is treated as coming from an older portalocker.
REDIS_LOCK_PROTOCOL_VERSION = 1
#: Seconds a probe waits for a reply that is in flight but not yet
#: buffered. After a non-blocking read comes up empty,
#: `RedisLock._drain_probe_replies` polls once with this timeout before
#: giving the pass up, so a reply a few milliseconds behind its
#: predecessor is collected in the same pass instead of after a full
#: jittered drain interval (#145). Only while replies are still
#: missing: once the expected count is in, the pass waits no more.
_PROBE_REPLY_GRACE = 0.005
#: Fixed part of the largest frame, in characters, the ping handler and
#: the reply parser will try to decode. A protocol record is a few
#: hundred bytes next to the channel name a ping carries inside its
#: response channel, so a lock adds the length of its own JSON-escaped
#: channel name to this allowance (see `RedisLock._max_frame_chars`).
#: Anything beyond that sum is somebody else's traffic (or an attempt
#: to make the decoder spend memory or stack) and is dropped unread.
_MAX_FRAME_CHARS = 4096
#: Frames one drain pass of `RedisLock._drain_probe_replies` reads past
#: the expected subscriber count before giving the pass up. The pass
#: keeps reading the buffer once the count is reached so a surplus reply
#: that has already arrived is seen, but a flood of frames on the
#: response channel must not keep it reading forever.
_SURPLUS_DRAIN_FRAMES = 16
#: Probes one attempt of `RedisLock.acquire` may run again at once, with
#: the subscription kept, after a probe that a departing subscriber made
#: inconclusive. Each lingering waiter that leaves costs one. When they
#: are spent, the attempt backs off as before, so no unelected lock stays
#: on the channel while it sleeps (see `RedisLock._resolve_lock_holders`).
_DEPARTURE_RETRIES = 3
#: Frames `RedisLock._await_self_check_frame` services from the held
#: subscription per polling interval. One read per interval let a
#: flood of pings on the channel queue the check's own ping behind the
#: noise for longer than the deadline; draining the buffer keeps the
#: handler current, and the cap keeps the response channel polled.
_HELD_SERVICE_FRAMES = 64


def _decode_frame(
    raw_data: typing.Any,
    max_chars: int = _MAX_FRAME_CHARS,
) -> dict[str, typing.Any] | None:
    """Decode one pubsub payload into a JSON object, or give up quietly.

    The lock channel and every response channel are writable by any
    client of the server, so a frame can be anything at all. Only a
    string, or UTF-8 bytes from a client that does not decode responses
    (redis-py's default, which the release accepted through
    ``json.loads``), of at most ``max_chars`` characters or bytes
    that decodes to a JSON object is accepted; everything else -
    oversized payloads, bytes that are not UTF-8, invalid JSON, numbers
    past the integer conversion limit, nesting deep enough to exhaust
    the parser, non-object documents - yields `None`. Catching every
    `Exception` is deliberate: the decoder raises plain `ValueError`,
    `RecursionError` and `MemoryError` as well as `JSONDecodeError`,
    and none of them may reach the worker's loss classifier.

    Args:
        raw_data: The payload exactly as received.
        max_chars: The largest payload to decode, in characters or
            bytes. A lock passes `RedisLock._max_frame_chars`, which
            adds its own channel name to the fixed `_MAX_FRAME_CHARS`.

    Returns:
        The decoded object, or `None` when the frame is not a record.
    """
    if not isinstance(raw_data, (str, bytes, bytearray)):
        return None
    if len(raw_data) > max_chars:
        return None
    try:
        data: typing.Any = json.loads(raw_data)
    except Exception:  # noqa: BLE001 - every decoder failure is a non-record
        return None
    if not isinstance(data, dict):
        return None
    return typing.cast('dict[str, typing.Any]', data)


def _read_frame(
    pubsub: redis.client.PubSub,
    timeout: float,
    ignore_subscribe_messages: bool = False,
) -> dict[str, typing.Any] | None:
    """Read one pubsub frame with the typed shape the lock expects.

    A thin wrapper around ``get_message``: redis-py does not annotate
    it, and the two keyword shapes the lock uses are kept apart so test
    doubles that only accept ``timeout`` keep working. Errors propagate.
    A decode error on a strict connection is deliberately *not* caught
    here: redis-py's pure-python parser stays in error after one
    undecodable frame, so swallowing the exception would leave a reader
    that never sees another frame while reporting the lock held. The
    lock avoids the error instead, by reading replies through a client
    that decodes with replacement (see `RedisLock._get_response_client`
    and `RedisLock._make_subscription_client`).

    Args:
        pubsub: The subscription to read from.
        timeout: Seconds the read may block.
        ignore_subscribe_messages: Passed through to redis-py.

    Returns:
        The frame, or `None` when nothing arrived.
    """
    if ignore_subscribe_messages:
        return typing.cast(
            'dict[str, typing.Any] | None',
            pubsub.get_message(
                ignore_subscribe_messages=True,
                timeout=timeout,
            ),
        )
    return typing.cast(
        'dict[str, typing.Any] | None',
        pubsub.get_message(timeout=timeout),
    )


def _slot_names(cls: type) -> list[str]:
    """Return every ``__slots__`` name of ``cls`` and its bases, mangled.

    Mirrors what copyreg collects for pickling: the ``__dict__`` and
    ``__weakref__`` pseudo slots are skipped and a private name is
    mangled the way the class body stored it.
    """
    names: list[str] = []
    for klass in cls.__mro__:
        declared: typing.Any = klass.__dict__.get('__slots__')
        if declared is None:
            continue
        if isinstance(declared, str):
            declared = [declared]
        for name in declared:
            if name in ('__dict__', '__weakref__'):
                continue
            if name.startswith('__') and not name.endswith('__'):
                stripped: str = klass.__name__.lstrip('_')
                if stripped:
                    name = f'_{stripped}{name}'
            names.append(name)
    return names


def _slot_is_filled(instance: object, name: str) -> bool:
    """Tell whether the slot ``name`` of ``instance`` holds a value.

    The slot is read with the attribute lookup of ``object`` itself. An
    empty slot raises `AttributeError` there, and nothing else is
    asked. ``hasattr`` goes on to the ``__getattr__`` of the class,
    which may answer with a default for the name, and such a default
    says nothing about the slot.

    Args:
        instance: The object that has the slot.
        name: The name the slot is stored under, see `_slot_names`.

    Returns:
        Whether the slot has a value.
    """
    try:
        object.__getattribute__(instance, name)
    except AttributeError:
        return False
    return True


def _restore_copy_state(twin: typing.Any, state: typing.Any) -> None:
    """Apply `RedisLock._copy_state` output the way ``copy`` would.

    A state of `None` restores nothing and calls no ``__setstate__``,
    which is how ``copy`` and ``pickle`` read a subclass's
    ``__getstate__`` that returns `None`.

    Without a ``__setstate__`` only a tuple of exactly two parts is
    read as a (dictionary, slot values) pair, and a part that is `None`
    is left alone: ``(None, slots)`` restores the slots and no
    dictionary, ``(dictionary, None)`` the dictionary and no slots.
    Every other state updates the instance dictionary.
    """
    if state is None:
        return
    setstate: typing.Any = getattr(twin, '__setstate__', None)
    if callable(setstate):
        setstate(state)
        return
    slots: dict[str, typing.Any] | None = None
    two_parts: bool = (
        isinstance(state, tuple)
        and len(typing.cast('typing.Sized', state)) == 2
    )
    if two_parts:
        state, slots = typing.cast('tuple[typing.Any, typing.Any]', state)
    if state is not None:
        vars(twin).update(state)
    if slots is not None:
        for name, value in slots.items():
            setattr(twin, name, value)


def _reduces_through_own_hook(cls: type) -> bool:
    """Report whether ``cls`` replaced the default reduce path.

    True for a class that defines ``__reduce_ex__`` or ``__reduce__``,
    and for a class with a reducer registered in
    ``copyreg.dispatch_table``. Those are the hooks ``copy.copy`` and
    ``copy.deepcopy`` consult for a class without ``__copy__`` and
    ``__deepcopy__``, which is what `RedisLock` was up to 4.4.2.
    """
    return cls in copyreg.dispatch_table or any(
        getattr(cls, name) is not getattr(RedisLock, name)
        for name in ('__reduce_ex__', '__reduce__')
    )


class _DefaultReducePathHook:
    """A copy hook that steps aside for a class with its own reduce hook.

    `RedisLock.__copy__` and `RedisLock.__deepcopy__` are wrapped in
    this descriptor. For `RedisLock` itself and for a subclass on the
    default reduce path it hands out the wrapped method, like a plain
    function would. For a subclass that reduces through its own hook
    (see `_reduces_through_own_hook`) the lookup raises
    ``AttributeError``, so the ``copy`` module finds no ``__copy__`` and
    no ``__deepcopy__`` on that class and falls back to the reduce hook
    itself. That is the dispatch such a subclass got in 4.4.2, where
    `RedisLock` had neither method: the hook builds the twin, for an
    idle and for a held lock, and nothing is added to it afterwards.
    """

    def __init__(self, function: typing.Callable[..., typing.Any]) -> None:
        self._function: typing.Callable[..., typing.Any] = function
        self._name: str = ''
        self.__doc__ = function.__doc__

    def __set_name__(self, owner: type, name: str) -> None:
        """Remember the method name for the ``AttributeError`` message."""
        del owner
        self._name = name

    def __get__(self, instance: object | None, owner: type) -> typing.Any:
        """Return the wrapped method, or hide it behind a reduce hook.

        Args:
            instance: The lock the attribute is read from, or `None`
                for a read from the class.
            owner: The class the attribute is read through.

        Raises:
            AttributeError: ``owner`` reduces through its own hook.
        """
        if _reduces_through_own_hook(owner):
            raise AttributeError(
                f'{owner.__name__!r} is copied through its own reduce '
                f'hook and has no {self._name!r}'
            )
        function: typing.Any = self._function
        return function.__get__(instance, owner)


_CopyHook = typing.TypeVar(
    '_CopyHook',
    bound=typing.Callable[..., typing.Any],
)


def _default_reduce_path_only(function: _CopyHook) -> _CopyHook:
    """Wrap a copy hook in `_DefaultReducePathHook`.

    Typed as returning the method unchanged, so a type checker sees an
    ordinary ``__copy__`` or ``__deepcopy__`` that a subclass can
    override, while the class holds the descriptor at runtime.
    """
    return typing.cast('_CopyHook', _DefaultReducePathHook(function))


#: The private response client of every lock that derived one, by the
#: identity of the lock. It lives here and not on the lock, because a
#: client holds thread locks and sockets, and a subclass that saves its
#: instance dictionary (as it could in 4.4.2) must stay able to pickle
#: and deep-copy that dictionary in every lock state. Nothing of it
#: travels with a saved state this way, so a copied or unpickled lock
#: starts without a response client and can never share one. Each entry
#: pairs the client with a weak reference to its lock, see
#: `_registered_response_client`. The library stores and clears an
#: entry with `_register_response_client` and never by assigning to the
#: lock, because an assignment runs a subclass's ``__setattr__``, which
#: may put the value in the instance dictionary after all. It reads an
#: entry with `_registered_response_client` and never through an
#: attribute of the lock, because `RedisLock` defines no attribute for
#: the client: 4.4.2 had none, and a subclass that keeps something of
#: its own under the name ``_response_client`` (in a slot, a property,
#: a class attribute or the instance dictionary) must find it untouched
#: and must not have it taken for the library's client. Every read,
#: write and removal is one dictionary operation on the lock's own key,
#: so the registry needs no lock of its own (which a forked child would
#: have to reinitialise). Deriving and closing one lock's client is
#: still serialised by that lock's state lock, see
#: `RedisLock._get_response_client`.
_response_clients: dict[
    int,
    tuple[weakref.ReferenceType[RedisLock], redis.client.Redis],
] = {}


def _forget_response_client(
    key: int,
    reference: weakref.ReferenceType[RedisLock],
) -> None:
    """Drop the registry entry of a lock that was collected unreleased.

    The weak reference callback of an entry in `_response_clients`.
    `RedisLock.release` closes and removes the client of a lock that is
    released, also when ``__del__`` calls it. This callback covers the
    lock that never got that far, so that an entry cannot outlive its
    lock and wait for a later lock at the same address. The client is
    only dropped here: redis-py closes the sockets of a connection that
    is garbage collected.

    Args:
        key: The identity the entry was stored under.
        reference: The dead weak reference of that entry.
    """
    entry: (
        tuple[weakref.ReferenceType[RedisLock], redis.client.Redis] | None
    ) = _response_clients.get(key)
    if entry is not None and entry[0] is reference:
        _response_clients.pop(key, None)


def _registered_response_client(lock: RedisLock) -> redis.client.Redis | None:
    """Return the response client `_response_clients` holds for ``lock``.

    An entry counts only while its weak reference still names this very
    lock, so an entry found under a reused identity belongs to nobody.

    Args:
        lock: The lock to look up.

    Returns:
        The client, or `None` when ``lock`` has none.
    """
    entry: (
        tuple[weakref.ReferenceType[RedisLock], redis.client.Redis] | None
    ) = _response_clients.get(id(lock))
    if entry is None or entry[0]() is not lock:
        return None
    return entry[1]


def _register_response_client(
    lock: RedisLock,
    response_client: redis.client.Redis | None,
) -> None:
    """Store, replace or clear the response client of ``lock``.

    Nothing is assigned on the lock, so no ``__setattr__`` of a subclass
    runs and nothing lands in the instance dictionary.

    Args:
        lock: The lock the client belongs to.
        response_client: The client to keep, or `None` to drop the
            entry without closing anything.
    """
    key: int = id(lock)
    if response_client is None:
        _response_clients.pop(key, None)
        return
    _response_clients[key] = (
        weakref.ref(
            lock,
            functools.partial(_forget_response_client, key),
        ),
        response_client,
    )


class _SharedResponsePool(typing.NamedTuple):
    """The reply pool derived from the connection pool of one caller."""

    #: The caller's pool, weakly, so that an entry found under a reused
    #: identity is never taken for the entry of the pool that has it now.
    owner: weakref.ReferenceType[redis.connection.ConnectionPool]
    #: The connection arguments of the caller's pool at derivation, and
    #: the limits of a pool that waits (see `_caller_pool_limits`).
    kwargs: dict[str, typing.Any]
    #: The pool the reply subscriptions take their connections from.
    pool: redis.connection.ConnectionPool


#: The reply pool of every connection pool a caller handed to a lock, by
#: the identity of that pool. On 4.4.2 the replies were read on the
#: caller's own pool, which builds a connection object once and keeps
#: it, so only the first hold on a client paid for one. A reply pool per
#: lock builds one for every hold, inside the deadline of its first
#: self-check or of its fenced confirm, and redis-py's connection set-up
#: gives the GIL away often enough to use that deadline up in a busy
#: process. So the locks on one caller's pool share one reply pool, and
#: each still has a response client of its own on top of it, see
#: `_response_clients`. An idle connection in a reply pool has no
#: socket, because a reply subscription disconnects its connection
#: before it hands it back. An entry lives as long as the caller's pool
#: and no longer than the collector needs to notice: the weak reference
#: callback `_forget_response_pool` removes it once that pool has been
#: collected, which on PyPy is a few collections after the pool became
#: unreachable. An entry holds the caller's pool weakly, and strongly
#: the caller's connection arguments, the limits of a pool that waits
#: and the reply pool built from them. With the arguments redis-py and
#: fakeredis give a client by themselves, none of these refers back to
#: the caller's pool or client. A connection argument that does keeps
#: the caller's pool alive through the entry, so the callback never
#: runs and the entry, both pools and their connection objects stay for
#: the life of the process. That is the case for an object of the
#: caller's that holds its client or pool, and for a streaming
#: credential provider of redis-py 8, which redis-py itself gives a
#: listener that holds the pool.
#: The key is the identity and not the pool, so that no ``__hash__`` or
#: ``__eq__`` of a caller's pool class is ever called. As with
#: `_response_clients`, every read, write and removal is one dictionary
#: operation on the pool's own key, so the table needs no lock, which a
#: forked child would have to reinitialise and a weak reference callback
#: could wait for. Two locks that derive at the same moment therefore
#: each read on the pool they derived, and the one stored last serves
#: the locks after them. A lock that built its own connection has a
#: reply pool of its own, as before.
_response_pools: dict[int, _SharedResponsePool] = {}


def _forget_response_pool(
    key: int,
    reference: weakref.ReferenceType[redis.connection.ConnectionPool],
) -> None:
    """Drop the entry of a caller's pool that was collected.

    The weak reference callback of an entry in `_response_pools`, so
    that an entry does not stay behind for good once the caller's pool
    is gone. The interpreter runs it when it has collected that pool,
    which on PyPy is some collections after the weak reference was
    cleared. An entry that is still there when a later pool gets the
    same address is not taken for that pool's (see
    `_serves_caller_pool`). The reply pool is only dropped here: its
    idle connections have no socket, and redis-py closes the socket of
    a connection that is garbage collected.

    Args:
        key: The identity the entry was stored under.
        reference: The dead weak reference of that entry.
    """
    entry: _SharedResponsePool | None = _response_pools.get(key)
    if entry is not None and entry.owner is reference:
        _response_pools.pop(key, None)


def _serves_caller_pool(
    entry: _SharedResponsePool,
    owner: redis.connection.ConnectionPool,
    kwargs: dict[str, typing.Any],
) -> bool:
    """Report whether ``entry`` is the reply pool ``owner`` needs now.

    The connection arguments are compared by identity, value for value.
    No ``__eq__`` of a caller's object is called that way, so a value
    that compares unequal to itself or raises still counts as unchanged
    for as long as it is the same object. redis-py changes the arguments
    of a live pool itself (a new retry policy, a new address during
    maintenance), and a reply pool derived before such a change would
    connect with the old ones. The limits of a caller's pool that waits
    are compared with them, in the same way, so a reply pool derived
    before the caller assigned its pool another limit or another wait
    does not go on serving that pool with the old one. A pool that
    raises at its limit has none of its limits among them, so nothing
    the caller assigns to one replaces its reply pool.

    Args:
        entry: The entry found under the identity of ``owner``.
        owner: The caller's pool.
        kwargs: The connection arguments of ``owner`` as they are now,
            with the limits `_caller_pool_limits` returns for it.

    Returns:
        True when ``entry`` was derived from this very pool with these
        very arguments and for the same pool and connection classes.
    """
    return (
        entry.owner() is owner
        and type(entry.pool) is type(owner)
        and entry.pool.connection_class is owner.connection_class
        and entry.kwargs.keys() == kwargs.keys()
        and all(kwargs[key] is value for key, value in entry.kwargs.items())
    )


#: The arguments that size a redis-py pool that waits at its limit: how
#: many connections it has, how long it waits for one, and the queue it
#: waits on. Such a pool keeps each as an attribute of the same name.
#: ``get_connection_kwargs`` holds the arguments of the connections
#: only, so a reply pool built from those alone has what its class
#: gives a pool whose caller named none of the three.
_POOL_LIMITS: tuple[str, ...] = ('max_connections', 'timeout', 'queue_class')

#: The limit of the reply pool of a caller's pool that raises at its
#: limit: the value its ``max_connections`` attribute is set to once
#: the pool is built (see `_derive_response_pool`). The number is far
#: above the reply waits the threads of one process have open on one
#: client at the same moment, so that no wait raises because of the
#: others. It is finite because a pool class may build from the
#: attribute after its constructor ran: a table with a slot per
#: connection at its first connection, or a queue of that length in
#: ``reset``, which redis-py calls again in a forked child. A list of
#: this length takes half a megabyte and a queue of this length is
#: filled in some tens of milliseconds. A reply wait beyond the limit
#: gets what the pool class raises at its limit, which for the
#: ``ConnectionPool`` of redis-py is ``MaxConnectionsError`` on
#: redis-py 8 and a ``ConnectionError`` on redis-py 5. ``probe`` raises
#: that error. On redis-py 8 so does every ``acquire`` that has a reply
#: to wait for, because the lock retries no ``MaxConnectionsError``. On
#: redis-py 5 such an ``acquire`` counts the plain ``ConnectionError``
#: as a failed attempt, tries again within its timeout and raises
#: ``AlreadyLocked`` when none of the attempts gets a connection. A
#: self-check that gets the error reports the lock lost. An ``acquire``
#: without fencing of a free channel reads no reply and is granted.
_REPLY_POOL_LIMIT: int = 2**16


def _waits_at_its_limit(pool: redis.connection.ConnectionPool) -> bool:
    """Report whether ``pool`` waits for a connection when it has none left.

    A pool of redis-py either raises at its limit or waits there, and
    the one class of redis-py that waits is ``BlockingConnectionPool``.
    A pool is told apart by its class and by nothing read from it: an
    instance of ``BlockingConnectionPool`` or of a class derived from
    it waits, and every other pool raises.

    A pool whose class is taken for the wrong kind still gets a reply
    pool of its own. A class that waits without deriving from
    ``BlockingConnectionPool`` gets what a pool that raises gets: a
    reply pool built from the connection arguments alone, with its
    ``max_connections`` attribute set to `_REPLY_POOL_LIMIT`
    afterwards. A class derived from ``BlockingConnectionPool`` that
    raises gets what a pool that waits gets: the limits of the caller's
    pool.
    """
    return isinstance(pool, redis.connection.BlockingConnectionPool)


def _caller_pool_limits(
    pool: redis.connection.ConnectionPool,
) -> dict[str, typing.Any]:
    """Return the limits of a caller's pool that waits, by argument name.

    A pool that raises at its limit has none of the three read, because
    its reply pool is built without them (see `_derive_response_pool`).
    A limit of a pool that waits is left out when it cannot be read,
    whether the pool has no such attribute or reading it raises, and a
    limit left out is left to the class.
    """
    limits: dict[str, typing.Any] = {}
    if _waits_at_its_limit(pool):
        for name in _POOL_LIMITS:
            with contextlib.suppress(Exception):
                limits[name] = getattr(pool, name)
    return limits


def _takes_callers_limit(
    name: str, value: typing.Any, own: typing.Any
) -> bool:
    """Report whether a reply pool that waits is built with a caller's limit.

    The reply pool never has fewer connections than its class gives a
    pool by itself, because that is what every reply pool had before
    the caller's limit was looked at, and a caller that kept its own
    pool small did not ask for fewer reply waits than that. It has more
    when the caller's pool has more. The wait and the queue class are
    the caller's whenever a pool can be built with them.

    Args:
        name: The limit, one of `_POOL_LIMITS`.
        value: What the caller's pool has for it.
        own: What the reply pool has for it when built without.

    Returns:
        True when the reply pool has to be built again with ``value``.
    """
    if value is own:
        return False
    if name == 'max_connections':
        return isinstance(value, int) and value > own
    if name == 'timeout':
        return value is None or isinstance(value, (int, float))
    return callable(value)


def _derive_response_pool(
    build: typing.Callable[..., redis.connection.ConnectionPool],
    limits: dict[str, typing.Any],
) -> redis.connection.ConnectionPool:
    """Build the reply pool of a caller's pool.

    The pool is built from the caller's connection arguments alone, and
    what happens next depends on what its class does at its limit (see
    `_waits_at_its_limit`).

    A pool that raises at its limit gets a reply pool with a limit of
    the library's own, `_REPLY_POOL_LIMIT`. The locks on one caller's
    pool share the reply pool, and the confirm of a fenced grant holds
    one of its connections while it waits. On 4.4.2 a fenced
    ``acquire`` of a free channel read no reply at all, so more such
    acquires at one moment than the reply pool has connections raise
    out of ``acquire`` where 4.4.2 acquired them all. No limit read
    from the caller's pool can be the right one for that, because the
    caller sized its pool for its own commands, and neither can the one
    of redis-py, whose own default differs between its releases and is
    within reach of a herd in some of them. redis-py compares
    ``max_connections`` with the number of connections a pool has built
    every time it builds one, and reads the attribute at that moment.
    So the attribute of the reply pool is set to `_REPLY_POOL_LIMIT`
    once the pool is built, whatever its class gave it: more where the
    class gives less, and less where the class gives more. The value is
    not handed to the constructor, because a pool class of the caller's
    may take its limit under another name and pass ``max_connections``
    on itself.

    The reply pool of a pool that waits at its limit takes no number of
    the library's. It serves what the caller's pool was sized for
    instead. On 4.4.2 the replies were read on the caller's own pool,
    so as many reply waits were open at the same moment as that pool
    had connections, and a wait beyond them lasted as long as the
    caller's pool waits. The first build shows what the class gives by
    itself, a number that differs between releases of redis-py, and the
    pool is built a second time only when the caller's pool has more
    connections than that, another wait or another queue class (see
    `_takes_callers_limit`).

    Whatever goes wrong after the first build keeps the pool of the
    first build, with what its class gives by itself. That is an
    attribute that cannot be assigned or read, a constructor that
    raises for a limit, and a constructor that takes a limit for an
    argument of its connections, whose first connection would then be
    handed it. Either way the lock still reads its replies on a pool of
    its own.

    Args:
        build: Builds a reply pool of the caller's pool class from the
            caller's connection arguments, and takes limits by keyword.
        limits: The limits of a caller's pool that waits, see
            `_caller_pool_limits`.

    Returns:
        The reply pool.

    Raises:
        TypeError: Propagated from the first build, for a pool class
            that rejects the arguments of the clone.
    """
    pool: redis.connection.ConnectionPool = build()
    try:
        if not _waits_at_its_limit(pool):
            pool.max_connections = _REPLY_POOL_LIMIT
            return pool
        wanted: dict[str, typing.Any] = {
            name: value
            for name, value in limits.items()
            if _takes_callers_limit(name, value, getattr(pool, name))
        }
        if not wanted:
            return pool
        sized: redis.connection.ConnectionPool = build(**wanted)
        if any(name in sized.connection_kwargs for name in wanted):
            return pool
    except Exception:  # noqa: BLE001 - any failure keeps the first build
        return pool
    return sized


def _shared_response_pool(
    owner: redis.connection.ConnectionPool,
    kwargs: dict[str, typing.Any],
    derive: typing.Callable[[], redis.connection.ConnectionPool],
) -> redis.connection.ConnectionPool | None:
    """Return the reply pool the locks on ``owner`` share.

    The pool is derived on the first call for ``owner`` and again when
    the entry no longer serves it (see `_serves_caller_pool`). A
    replaced pool is dropped as it is. Nothing is disconnected: a reply
    subscription still reading on it keeps its connection and
    disconnects it when it closes, an idle connection in it has no
    socket, and ``disconnect`` of a ``BlockingConnectionPool`` of
    redis-py 5.0 takes the connections in use as well.

    Args:
        owner: The caller's pool.
        kwargs: The connection arguments of ``owner`` with the limits
            `_caller_pool_limits` returns for it, used to tell whether
            an existing entry still serves it.
        derive: Builds a reply pool for ``owner``.

    Returns:
        The shared reply pool, or `None` for a pool that takes no weak
        reference, which gets a reply pool per lock instead because
        nothing could tell when its entry has to go.

    Raises:
        TypeError: Propagated from ``derive``, for a pool class that
            rejects the arguments of the clone.
    """
    key: int = id(owner)
    entry: _SharedResponsePool | None = _response_pools.get(key)
    if entry is not None and _serves_caller_pool(entry, owner, kwargs):
        return entry.pool
    try:
        reference: weakref.ReferenceType[redis.connection.ConnectionPool] = (
            weakref.ref(owner, functools.partial(_forget_response_pool, key))
        )
    except TypeError:
        return None
    pool: redis.connection.ConnectionPool = derive()
    _response_pools[key] = _SharedResponsePool(reference, kwargs, pool)
    return pool


def _keep_first_error(
    first_error: Exception | None,
    error: Exception,
) -> Exception:
    """Pick the error a multi-step teardown should re-raise.

    `RedisLock.release` and `RedisLock._unsubscribe` run every teardown
    step even when an earlier one fails, so they can end up holding more
    than one error. The first one describes what actually went wrong,
    and the later ones are usually the same dead connection hitting the
    next step. The first error is therefore kept and any later error is
    logged instead of raised, so it cannot replace the original cause.

    Args:
        first_error: The error kept so far, or `None` when every earlier
            step succeeded.
        error: The error raised by the step that just failed.

    Returns:
        `error` when it is the first failure, otherwise `first_error`
        unchanged, with `error` logged as a suppressed secondary
        failure.
    """
    if first_error is None:
        return error
    logger.warning(
        'Suppressed secondary error while releasing redis lock: %r',
        error,
    )
    return first_error


#: Errors that mean the subscription connection itself died, as opposed
#: to a bug inside the message handler or the redis-py reader. The
#: distinction only affects how the failure is logged and reported: any
#: worker failure while the lock is held is treated as a loss, because a
#: subscription nobody services stops answering pings and gets reaped by
#: the next prober regardless of why its reader died.
_CONNECTION_LOSS_ERRORS: tuple[type[BaseException], ...] = (
    redis_exceptions.ConnectionError,
    redis_exceptions.TimeoutError,
    OSError,
)


class RedisLockSelfCheckError(redis_exceptions.ConnectionError):
    """A held lock could not deliver a message to itself in time.

    Raised on the keep-alive worker thread when the periodic self-check
    (the opt-in ``self_check_interval`` of `RedisLock`) publishes a ping
    to the lock's own channel and this holder's own reply does not come
    back through the response-channel machinery within the deadline.

    It subclasses ``redis.exceptions.ConnectionError`` deliberately: a
    holder that cannot complete its own round trip is, for locking
    purposes, disconnected. It can no longer observe revocations and it
    cannot answer another prober's ping either, so the next contended
    probe would reap its connection anyway. `RedisLock` therefore
    classifies a failed self-check as a connection loss and surfaces it
    exactly like a socket error: `RedisLock.lost` turns `True`,
    `RedisLock.ensure_held` and the ``with`` block exit raise
    :exc:`~portalocker.exceptions.LockLostError` with this error as
    ``__cause__``, ``on_lost`` fires, and ``interrupt_on_lost`` behaves
    as it would for a dead socket.

    .. versionadded:: 4.2.0
    """


class _SelfCheckAbandoned(Exception):  # noqa: N818 - control flow, no error
    """Internal control flow: the lock left ``HELD`` mid-self-check.

    Raised by `RedisLock._await_self_check_frame` when a concurrent
    `RedisLock.release` moved the state on while a self-check was still
    waiting for a frame, and caught by `RedisLock._self_check_tick`: a
    lock that stopped being held has nothing left to verify, so the
    check simply stops, declaring neither success nor loss. Never
    leaves this module.
    """


def _optional_redis_errors(name: str) -> tuple[type[BaseException], ...]:
    """Look up a redis-py exception class that may not exist yet.

    portalocker supports redis-py 5.0 and newer, while some exception
    classes only appeared later, so tables of exception types cannot
    always reference them directly. The lookup returns a tuple so a
    missing name simply contributes nothing when splatted into such a
    table.

    Args:
        name: Attribute name to look up on ``redis.exceptions``.

    Returns:
        A one-element tuple with the class, or an empty tuple when this
        redis-py release does not define it.
    """
    error_class: type[BaseException] | None = getattr(
        redis_exceptions,
        name,
        None,
    )
    if error_class is None:
        return ()
    return (error_class,)


#: ``redis_exceptions.ConnectionError`` subclasses that retrying cannot
#: cure, so `RedisLock._try_subscribe` must not classify them as
#: transient blips: burning the acquire timeout on them would bury the
#: real problem under "could not subscribe" noise and end in a
#: misleading ``AlreadyLocked``. The judgement per subclass:
#:
#: - ``AuthenticationError`` and ``AuthorizationError``: wrong or
#:   insufficient credentials repeat identically on every retry.
#: - ``MaxConnectionsError``: a factory-supplied pool at its cap is
#:   exhausted by the application itself; a tight retry loop does not
#:   free the connections the application holds, and the subscription
#:   would need one for the whole hold anyway. (The built-in derivation
#:   builds a fresh pool for every subscription and takes one
#:   connection from it, so from there this cannot fire at all.)
#: - ``ExternalAuthProviderError`` (redis-py 8+): the credential
#:   provider machinery failed, which is configuration, not weather.
#:
#: Deliberately still transient: ``BusyLoadingError`` (the server is
#: loading its dataset after a restart and finishes on its own, the
#: canonical condition worth waiting out) and Sentinel's
#: ``MasterNotFoundError`` (a failover in progress resolves within
#: seconds, and Sentinel setups reach this code only through
#: ``subscription_connection_factory`` anyway).
_NON_TRANSIENT_SUBSCRIBE_ERRORS: tuple[type[BaseException], ...] = (
    redis_exceptions.AuthenticationError,
    redis_exceptions.AuthorizationError,
    redis_exceptions.MaxConnectionsError,
    *_optional_redis_errors('ExternalAuthProviderError'),
)


def _is_transient_connection_error(error: BaseException) -> bool:
    """Report whether ``error`` is a retry-worthy connection blip.

    The one classification both halves of an acquire attempt share: a
    subscribe failure in `RedisLock._try_subscribe` and a probe failure
    in `RedisLock._acquire_attempt` cost one attempt when the error is
    connection weather, and are terminal otherwise. Weather means a
    ``redis_exceptions.ConnectionError`` or ``TimeoutError`` that is not
    one of the `_NON_TRANSIENT_SUBSCRIBE_ERRORS`, which repeat
    identically on every retry.

    Args:
        error: Whatever the attempt raised.

    Returns:
        True when the caller should burn one attempt and retry, False
        when the error must propagate after a full release.
    """
    if not isinstance(
        error,
        (redis_exceptions.ConnectionError, redis_exceptions.TimeoutError),
    ):
        return False
    return not isinstance(error, _NON_TRANSIENT_SUBSCRIBE_ERRORS)


#: Signature of the exception handler a `PubSubWorkerThread` escalates
#: through. redis-py annotates the error parameter as ``Exception`` but
#: passes ``BaseException`` at runtime; this alias states the runtime
#: truth.
_WorkerExceptionHandler = typing.Callable[
    [
        BaseException,
        'redis.client.PubSub',
        'redis.client.PubSubWorkerThread',
    ],
    None,
]

#: Signature of the per-iteration hook `PubSubWorkerThread` runs after
#: every subscription read, receiving the pubsub it is reading. The
#: only registered tick is `RedisLock._self_check_tick`, and only when
#: ``self_check_interval`` is set. Anything the tick raises is routed
#: through the worker's exception handler like a read failure.
_WorkerTick = typing.Callable[['redis.client.PubSub'], None]


class _LockState(enum.Enum):
    """Lifecycle of one `RedisLock` instance.

    The state answers one question for the failure paths: when the
    keep-alive worker dies, was this lock merely trying to acquire
    (`ACQUIRING`, the failure costs one attempt) or did it own the lock
    (`HELD`, the failure is a loss the application must hear about)?
    `RedisLock._on_worker_exception` makes that call on the worker
    thread while `RedisLock.acquire` transitions on the calling thread,
    so every transition and read runs under ``RedisLock._state_lock``.

    `LOST` is deliberately sticky: `RedisLock.release` keeps it (and the
    causal error) so the loss stays observable through
    `RedisLock.lost` and the ``with`` block exit after the teardown ran.
    Only the next `RedisLock.acquire` resets a lost instance.
    """

    #: Nothing acquired and nothing in flight.
    IDLE = 'idle'
    #: `RedisLock.acquire` is running but has not confirmed ownership.
    #: A worker failure in this state fails one attempt, nothing more.
    ACQUIRING = 'acquiring'
    #: The lock is owned. Set by `RedisLock._confirm_held` only.
    HELD = 'held'
    #: The lock was owned and was revoked from outside. Set by
    #: `RedisLock._on_worker_exception` only.
    LOST = 'lost'


class _ConfirmVerdict(enum.Enum):
    """Outcome of one confirm-probe round after an exclusive promotion.

    Produced by `RedisLock._confirm_probe_verdict` and consumed by
    `RedisLock._confirm_exclusive_promotion`: one clean round confirms
    the promotion, an outranking holder demotes it, and anything
    undecided makes the round inconclusive so the confirm asks again
    instead of concluding from noise (#145).
    """

    #: No holder outranks the promotion and nobody is undecided.
    CONFIRMED = 'confirmed'
    #: A lower-id 4.2 pending peer may be promoting on a stale view of
    #: its own, so this round proves nothing either way.
    RETRY = 'retry'
    #: A holder outranks the promotion and the writer gives it up.
    DEMOTE = 'demote'


class RedisLockMode(str, enum.Enum):
    """What a participant claims to be doing with the lock.

    The member values are the strings that travel in the ``mode`` field of
    a holder record, which is why this is a `str` subclass: a member
    compares equal to its own wire value.

    `PENDING` is the member that makes the protocol work. An exclusive
    waiter announces itself on the channel before it owns anything, which
    is what lets competing writers elect a single winner among themselves
    and what stops an endless stream of readers from starving a writer.
    """

    #: The holder owns the lock alone. Nobody else may join.
    EXCLUSIVE = 'exclusive'
    #: The holder wants the lock exclusively but does not have it yet. It
    #: is competing in the election and blocking new shared holders.
    PENDING = 'pending'
    #: The holder is a reader. Any number of shared holders may hold the
    #: lock at the same time.
    SHARED = 'shared'


class RedisLockHolder(typing.NamedTuple):
    """One participant's answer to a liveness ping.

    A probe collects one of these per subscriber on the lock channel and
    the whole acquisition decision is made from the resulting list.

    Example:
        >>> from portalocker import redis
        >>> holder = redis.RedisLockHolder('a1b2', redis.RedisLockMode.SHARED)
        >>> holder.holder_id, holder.mode.value, holder.legacy
        ('a1b2', 'shared', False)
        >>> holder.elected is None
        True
    """

    #: The answering lock's `RedisLock.holder_id`, or a synthetic
    #: ``legacy-<n>`` id for a reply that carried no identity.
    holder_id: str
    #: The mode the holder advertised at the moment it answered.
    mode: RedisLockMode
    #: True when the reply could not be read as a protocol record, so its
    #: contents were assumed rather than parsed. Such a holder is always
    #: reported as `RedisLockMode.EXCLUSIVE`, because a portalocker
    #: release old enough not to speak the protocol has no notion of
    #: shared locks and must block everyone.
    legacy: bool = False
    #: Whether the holder advertised a won election. True and False come
    #: from the ``elected`` field portalocker 4.2.0 added to the record,
    #: while `None` means the reply carried no readable field at all, so
    #: the holder runs a pre-4.2 release. That distinction is what the
    #: mixed-version fallback keys on: a pre-4.2 pending writer reruns
    #: the id election and cannot be told to defer, so an incumbent
    #: forfeits to it exactly as 4.1 did (see
    #: `RedisLock._must_forfeit`).
    elected: bool | None = None


class PubSubWorkerThread(redis.client.PubSubWorkerThread):
    """redis-py's pubsub reader thread, with failures routed to the lock.

    The subscription this thread services *is* the lock. While it runs,
    the holder answers liveness pings and Redis keeps counting it as a
    subscriber. If the thread were to die quietly - a dropped connection,
    a protocol error - the owning process would carry on believing it
    still holds a lock that every other process now considers released,
    which is exactly the split-brain this lock exists to avoid.

    redis-py's read loop already catches `BaseException` and hands it to
    the ``exception_handler`` passed at construction, which is
    `RedisLock._on_worker_exception` here. That handler decides whether
    the failure is a loss (the lock was held) or a failed attempt (the
    lock was still being acquired). This subclass adds two things.

    It owns the read loop instead of inheriting it, because redis-py's
    loop sets its running flag from *inside* the thread and ``stop()``
    clears that same flag: a ``stop()`` issued after ``start()`` but
    before the new thread reached ``run()`` was overwritten by the
    thread's own set, the loop then ran forever, and the ``join()`` in
    `RedisLock._unsubscribe` hung with it. `RedisLock.acquire` tears a
    fresh subscription down microseconds after starting it whenever a
    confirm is refused, an election is lost or ``fail_when_locked``
    gives up, so a CPU-starved worker thread made that ordering real.
    Here `stop` records the request in an event that `run` consults
    before every read, so a stop can never be lost, however early it
    lands. redis-py's own ``_running`` flag is left unused.

    It also adds a last-ditch layer: an exception escaping ``run``
    itself - a failure inside the handler, or inside the
    ``pubsub.close()`` that runs after the loop - is routed into the
    same handler instead of dying with the thread.
    """

    #: Set by `stop`, read by `run` before every read. An event rather
    #: than redis-py's cleared-on-stop flag so a stop that precedes the
    #: thread's first instruction still takes effect.
    _stop_requested: threading.Event
    #: Optional hook run after every read, or `None` for the plain read
    #: loop. See `_WorkerTick`.
    _tick: _WorkerTick | None

    def __init__(
        self,
        pubsub: redis.client.PubSub,
        sleep_time: float,
        daemon: bool = False,
        exception_handler: _WorkerExceptionHandler | None = None,
        tick: _WorkerTick | None = None,
    ) -> None:
        """Create the reader thread without starting it.

        Args:
            pubsub: The subscribed pubsub to read from.
            sleep_time: Seconds each ``get_message`` waits for a frame,
                which is also how long a `stop` takes to be noticed.
            daemon: Whether the thread may be abandoned at interpreter
                exit. `RedisLock` always passes `True`.
            exception_handler: Receives everything the read loop raises.
                Without one, errors propagate and end the thread.
            tick: Optional hook run once per loop iteration, after the
                read, with the pubsub as its argument. `RedisLock` uses
                it for the opt-in self-check, and `None` (the default)
                keeps the loop a plain read loop.
        """
        # redis-py annotates the handler parameter as taking `Exception`
        # while passing `BaseException` at runtime; the cast states the
        # runtime truth instead of narrowing this class's signature.
        super().__init__(
            pubsub,
            sleep_time,
            daemon=daemon,
            exception_handler=typing.cast('typing.Any', exception_handler),
        )
        self._stop_requested = threading.Event()
        self._tick = tick

    def stop(self, timeout: float | None = None) -> None:
        """Ask the read loop to end after its current read.

        Safe to call at any point in the thread's life, including before
        `run` started and after it ended. The loop closes the pubsub on
        its way out, which disconnects the subscription socket.

        Args:
            timeout: Accepted because redis-py 8.2 added it to
                ``PubSubWorkerThread.stop``, where it bounds a join.
                This method never waits for the thread, with or
                without a value, so it has nothing to bound.
        """
        del timeout  # Part of the redis-py 8.2 signature only.
        self._stop_requested.set()

    def run(self) -> None:
        """Read from the subscription, routing every failure to the lock.

        Raises:
            BaseException: Whatever escaped the underlying reader, only
                when no ``exception_handler`` was registered. With a
                handler registered nothing propagates: the handler is
                the escalation path and this thread simply ends.
        """
        # The pubsub attribute is unannotated in redis-py, and the
        # handler is stored as redis-py's narrower annotation; both
        # casts restore the real types.
        pubsub: redis.client.PubSub = typing.cast(
            'redis.client.PubSub',
            self.pubsub,
        )
        handler: _WorkerExceptionHandler | None = typing.cast(
            '_WorkerExceptionHandler | None',
            self.exception_handler,
        )
        try:
            self._read_until_stopped(pubsub, handler)
        except BaseException as error:
            if handler is None:
                raise
            handler(error, pubsub, self)

    def _read_until_stopped(
        self,
        pubsub: redis.client.PubSub,
        handler: _WorkerExceptionHandler | None,
    ) -> None:
        """Poll the subscription until `stop` was called, then close it.

        The loop body is redis-py's: one ``get_message`` per iteration,
        bounded by ``sleep_time``, with every failure handed to the
        handler (the handler stops the thread, so a dead socket ends the
        loop through it). Two things differ: the loop condition (see the
        class docstring), and an optional ``tick`` hook run after every
        read inside the same protection, so a failing tick escalates
        exactly like a failing read.

        Args:
            pubsub: The subscribed pubsub to read from.
            handler: The failure handler, or `None` to let failures
                propagate to `run`.
        """
        while not self._stop_requested.is_set():
            try:
                _read_frame(
                    pubsub,
                    self.sleep_time,
                    ignore_subscribe_messages=True,
                )
                if self._tick is not None:
                    self._tick(pubsub)
            except BaseException as error:  # noqa: PERF203
                if handler is None:
                    raise
                handler(error, pubsub, self)
        pubsub.close()


def _replace_restored_values(
    twin: RedisLock,
    restored: dict[str, typing.Any],
    fresh: dict[str, typing.Any],
) -> None:
    """Replace the per-holder values a restored twin carried over.

    Only names the twin already has are touched, in its instance
    dictionary or in a filled slot.

    Args:
        twin: The restored lock.
        restored: The instance dictionary of `twin`.
        fresh: The replacement value per name.
    """
    slots: frozenset[str] = frozenset(_slot_names(type(twin)))
    for name, value in fresh.items():
        if name in restored:
            restored[name] = value
        elif name in slots and _slot_is_filled(twin, name):
            # Stored through the slot itself, past a subclass's
            # ``__setattr__``, like the dictionary entries above.
            object.__setattr__(twin, name, value)


def _register_twin(twin: RedisLock, restored: dict[str, typing.Any]) -> None:
    """Register a restored twin for the fork hook, when it can be.

    The fork hook reads both Python locks of every registered lock, so a
    twin without them stays unregistered, as a lock restored without the
    constructor was in 4.4.2. The registry is a set, and a class that
    defines ``__eq__`` without ``__hash__`` cannot be put in one. Its
    twin stays unregistered as well, like every copy was in 4.4.2,
    instead of failing the copy on the `TypeError` of the hash.

    Args:
        twin: The restored lock.
        restored: The instance dictionary of `twin`.
    """
    if '_state_lock' in restored and '_mode_lock' in restored:
        with contextlib.suppress(TypeError):
            utils._live_locks.add(twin)  # pyright: ignore[reportPrivateUsage]


def _next_probe_frame(
    pubsub: redis.client.PubSub,
    grace: float,
    replies_missing: bool,
) -> dict[str, typing.Any] | None:
    """Read the next buffered frame of a probe, with a grace wait.

    When the buffer is empty but the next reply may be in flight, one
    short real wait collects it in this pass. Once every expected reply
    is in, nothing is waited for: a longer probe is a wider window for a
    waiter that backs off to make it inconclusive.

    Args:
        pubsub: The response subscription of the probe.
        grace: The longest wait for a reply in flight, zero for none.
        replies_missing: Whether fewer replies than subscribers are in.

    Returns:
        The next frame, or `None` when there is none.
    """
    message: dict[str, typing.Any] | None = _read_frame(pubsub, 0)
    if message is None and grace > 0 and replies_missing:
        message = _read_frame(pubsub, grace)
    return message


class RedisLock(utils.LockBase['RedisLock']):
    """A Redis lock held by a pub/sub subscription.

    A keep-alive thread maintains the subscription. Ownership ends when
    Redis removes it, without waiting for a lease to expire. Detecting a
    crashed process or broken connection can still take time, especially
    during a network partition.

    The holder observes loss separately, when its keep-alive thread
    detects the failed connection. `lost` turns True, `ensure_held` and
    the ``with``
    block exit raise :exc:`~portalocker.exceptions.LockLostError`, an
    optional `on_lost` callback fires, and (by default in 4.2, opt-in
    from 5.0.0) the main thread is interrupted. The subscription lives
    on a dedicated connection that never retries or reconnects, because
    a transparently resurrected subscription would be a silent
    re-acquisition. A read exceeding the configured ``socket_timeout``
    also counts as a loss.

    A note on ``os.fork``: a forked child inherits the lock object and
    the parent's sockets. The child's `release` (or garbage collection
    of its copy) only drops the child's local references; the network
    teardown is skipped in any process other than the one that
    subscribed, because an UNSUBSCRIBE over the inherited socket would
    silently revoke the *parent's* lock without the parent ever being
    told. A child that needs the lock must construct its own instance.

    A note on copying: ``copy.copy`` and ``copy.deepcopy`` of an idle
    lock return an independent idle lock with the same configuration
    and its own `holder_id`, and raise ``TypeError`` for a lock that is
    active (see `__copy__` and `__deepcopy__`). A deep copy copies the
    configuration with it, so the twin shares no mutable value with the
    original, only a connection the caller supplied. Pickling the base
    class fails with pickle's own error (``TypeError``, or
    ``pickle.PicklingError`` from protocols 0 and 1 on Python 3.10),
    because its state holds thread locks. A subclass with its own
    ``__getstate__`` and ``__setstate__`` decides what travels, for a
    pickle and for a copy. A subclass with its own ``__reduce_ex__`` or
    ``__reduce__`` is copied through that hook and nothing else, also
    while it is held, because both copy methods step aside for it.

    Set `health_check_interval` when creating the Redis connection to help
    detect failures on idle connections. Health checks and socket timeouts
    do not provide a fixed detection bound for every network failure.

    Mixing versions on one channel has a known limitation: portalocker
    3.2.0 and older holders all share one connection name, so one live
    plus one crashed legacy holder cannot be told apart and the channel
    stays blocked until the crashed holder's TCP connection dies on its
    own (see `legacy_client_name`).

    The lock requires a single standalone Redis endpoint. Every
    acquisition decision starts from ``PUBSUB NUMSUB``, which is
    node-local in Redis Cluster and replica setups while message delivery
    is cluster-wide, so two writers subscribed through different nodes
    would each count one subscriber and both take the uncontended fast
    path. Point every participant at the same standalone server.

    The lock channel must be reserved for portalocker clients. Every
    decision starts from ``PUBSUB NUMSUB``, which counts any subscriber
    of the channel, and replies arrive on channels any client can
    publish to, so a client that subscribes without answering pings
    blocks every exclusive acquire for as long as it lives (the lock
    logs a warning naming the channel when that happens, see
    `_warn_foreign_subscribers`), and a client that publishes forged
    records can keep every probe inconclusive. Give lower-trust users
    Redis ACL channel permissions that exclude the lock channel and its
    ``<channel>-*`` response channels (``resetchannels &<other>``), and
    treat anybody who can publish on the channel as a lock participant.

    With ``fencing=True`` every participant on a channel must also use
    the same logical Redis database: pub/sub is database-agnostic, so
    the channel is shared across databases, while the counter key is
    not, so writers on different ``db`` numbers would share the lock but
    draw tokens from different counters (see `fence_key`).

    Args:
        channel: the redis channel to use as locking key.
        connection: an optional redis connection if you already have one
            or if you need to specify the redis connection. A connection
            given here is never closed by the lock; one created by the
            lock itself is closed on release. Commands and pings go out
            on it. The subscription that holds the lock and the replies
            to probes and self-check pings are read on private clients
            derived from its connection pool, not through its
            ``pubsub()``.
        timeout: timeout when trying to acquire a lock
        check_interval: check interval while waiting
        fail_when_locked: Raise :exc:`~portalocker.exceptions.AlreadyLocked`
            when the first acquisition attempt is blocked, without
            retrying until the timeout.
        thread_sleep_time: sleep time between fetching messages from redis to
            prevent a busy/wait loop. In the case of lock conflicts this
            increases the time it takes to resolve the conflict. This should
            be smaller than the `check_interval` to be useful.
        unavailable_timeout: How long a probe waits for a conflicting
            holder to reply. Probing can extend the total acquisition
            time beyond `timeout`.
        redis_kwargs: The redis connection arguments if no connection is
            given. The `DEFAULT_REDIS_KWARGS` are used as default, if you want
            to override these you need to explicitly specify a value (e.g.
            `health_check_interval=0`)
        flags: `LockFlags.EXCLUSIVE` (the default) or `LockFlags.SHARED`.
            Shared holders may coexist, while an exclusive holder waits for
            all shared holders to release. Other flag combinations are
            rejected; use `fail_when_locked` for non-blocking acquisition.
        on_lost: Callback invoked exactly once when a held lock is lost,
            with this lock as its only argument. It runs on the
            keep-alive worker thread, so keep it short, do not block in
            it, and do not take application locks inside it; anything it
            raises is caught and logged rather than propagated.
            Calling `release` on the lost lock inside the callback is
            allowed: the teardown skips joining the worker thread it is
            running on, and that thread exits on its own right after
            the callback returns. The
            loss is recorded first and the callback runs afterwards, so
            `lost` can already be `True` while the callback has not run
            yet: code that needs the callback to have completed must
            wait on the callback, not on `lost`. `None` (the default)
            disables the callback.
        interrupt_on_lost: Whether losing a held lock also interrupts
            the main thread with a `KeyboardInterrupt`. The default
            (`None`) currently behaves as `True` and emits a
            `DeprecationWarning` at the moment a loss actually triggers
            the interrupt: portalocker 5.0.0 flips the default to
            `False`, surfacing losses only through
            :exc:`~portalocker.exceptions.LockLostError`, `ensure_held`,
            `lost`, the ``with`` block exit and `on_lost`. Pass an
            explicit `True` or `False` to opt out of the warning.
            Delivery of the interrupt is best effort either way: it is
            a no-op under a custom ``SIGINT`` disposition, deferred
            while the main thread blocks in a C call, and catchable as
            an ordinary `KeyboardInterrupt`.
        subscription_connection_factory: Escape hatch for connection
            setups the built-in derivation cannot reproduce (Sentinel,
            cluster, custom pools). When given, every subscription
            attempt calls it for a fresh client instead of deriving one
            from the command connection, and the lock closes that
            client again when the attempt ends. The returned client
            must yield connections that do not retry or reconnect, or
            the loss guarantee above silently disappears.
        self_check_interval: Seconds between opt-in end-to-end
            self-checks of a held lock, or `None` (the default) for
            none. Socket-level loss detection cannot see a half-open
            link - a partition that never delivers a TCP reset - so
            when set, the holder periodically publishes a liveness ping
            to its own channel and requires its own reply back through
            the response-channel machinery within
            ``min(self_check_interval, unavailable_timeout)`` seconds.
            A failed check is a loss, classified and surfaced exactly
            like a socket error (`RedisLockSelfCheckError` as the
            ``__cause__``). Costs one publish, one short-lived
            response subscription and one channel-wide reply round per
            interval per holder, which is why it is opt-in. Note the
            check verifies the whole loop through the command
            connection too, so a holder whose command path is down
            also loses the lock - deliberately, since such a holder
            cannot answer other probers either.
        fencing: When `True`, every exclusive grant draws a
            monotonically increasing fencing token (``INCR`` on
            `fence_key`, stored in `fence_token`) that resources able
            to check fences can use to reject writes from a stale
            holder. Off by default because it reintroduces key state:
            the counter key never expires, by design, since
            monotonicity must survive idle periods. Shared grants
            never draw a token, and only grants from locks with
            fencing enabled bump the counter, so the ordering
            guarantee covers exactly the exclusive grants of
            fencing-enabled 4.2+ writers on the channel.

    Example:
        Two readers can hold the same channel at the same time, while a
        writer would have to wait for both of them:

        >>> import fakeredis
        >>> import portalocker
        >>> connection = fakeredis.FakeStrictRedis(
        ...     server=fakeredis.FakeServer(), decode_responses=True
        ... )
        >>> reader = portalocker.RedisLock(
        ...     'shared_channel',
        ...     connection=connection,
        ...     flags=portalocker.LockFlags.SHARED,
        ... )
        >>> other_reader = portalocker.RedisLock(
        ...     'shared_channel',
        ...     connection=connection,
        ...     flags=portalocker.LockFlags.SHARED,
        ... )
        >>> with reader, other_reader:
        ...     print('both readers are in')
        both readers are in
    """

    redis_kwargs: dict[str, typing.Any]
    thread: PubSubWorkerThread | None
    channel: str
    timeout: float
    connection: redis.client.Redis | None
    pubsub: redis.client.PubSub | None = None
    close_connection: bool
    flags: constants.LockFlags
    holder_id: str
    mode: RedisLockMode
    writer_elected: bool
    #: Callback fired once per loss on the worker thread, or `None`.
    on_lost: typing.Callable[[RedisLock], None] | None
    #: Whether a loss also interrupts the main thread. Defaults to True
    #: in 4.2.0; the default flips to False in 5.0.0.
    interrupt_on_lost: bool
    #: Factory for the dedicated subscription client, or `None` to
    #: derive one from the command connection.
    subscription_connection_factory: (
        typing.Callable[[], redis.client.Redis] | None
    )
    #: Seconds between end-to-end self-checks of a held subscription,
    #: or `None` (the default) to run none. See `_self_check_tick`.
    self_check_interval: float | None
    #: Whether every exclusive grant draws a fencing token. See
    #: `fence_token`.
    fencing: bool
    #: Whether the caller chose `interrupt_on_lost` explicitly. When
    #: False, the 4.2.0 default of True is in effect and a loss that
    #: interrupts also announces the 5.0.0 default change.
    _interrupt_on_lost_set: bool
    #: The client owning the zero-retry subscription connection, built
    #: per attempt by `_start_subscription` and closed with it. Always
    #: owned by the lock, also when it came out of
    #: `subscription_connection_factory`.
    _subscription_client: redis.client.Redis | None
    #: The pid `_start_subscription` last ran in, or `None` without a
    #: subscription. A forked child inherits the lock object and its
    #: sockets, and a teardown running in a pid other than this one
    #: must only drop its local references: any socket operation - the
    #: UNSUBSCRIBE most of all - would act on the *parent's* live
    #: subscription, silently releasing a lock the parent still
    #: believes it holds (the same hazard redis-py's pools guard with
    #: ``_checkpid``). See `_in_subscribing_process`.
    _subscription_pid: int | None
    #: Where this instance is in its lifecycle. See `_LockState`.
    #: Together with `_lost_error` it is guarded by the ``_state_lock``
    #: every `utils.LockBase` instance owns (documented there as the
    #: guard for acquire/release state transitions, which is exactly
    #: what this is, and reinitialized in forked children so a fork
    #: taken while the worker thread holds it cannot deadlock the
    #: child). The worker thread records failures under it while
    #: `acquire` confirms ownership under it, which is what makes the
    #: loss-versus-confirm race safe (see `_confirm_held`).
    #: Deliberately separate from `_mode_lock`: that lock serializes
    #: the ``(mode, elected)`` snapshot taken for every ping answer, a
    #: hot path that must not contend with lifecycle transitions, and
    #: no code path ever holds both locks at once, so no lock ordering
    #: needs to exist between them.
    _lock_state: _LockState
    #: The error that killed the keep-alive worker, kept until the next
    #: `acquire` so :exc:`~portalocker.exceptions.LockLostError` can carry it
    #: as ``__cause__``. Guarded by `_state_lock`.
    _lost_error: BaseException | None
    #: Monotonic instant the next self-check is due. Meaningful only
    #: while the lock is held: armed by `_confirm_held`, re-armed by
    #: `_self_check_tick` after every passed check. Guarded by
    #: `_state_lock`.
    _next_self_check: float
    #: Token of the current or most recent fenced grant, or `None`.
    #: Guarded by `_state_lock`. See `fence_token`.
    _fence_token: int | None
    #: Serializes `mode` and `writer_elected` transitions with
    #: `channel_handler`'s snapshot of ``(holder_id, mode, elected)``.
    #: The handler runs on the worker thread while `acquire` promotes on
    #: the main thread. Without this lock a probe could read ``pending``
    #: from a writer already committed to promoting itself, or a torn
    #: ``(mode, elected)`` pair from the middle of a transition. Like
    #: the state lock it is reinitialized in forked children (reported
    #: through `_fork_reinit_locks`): the worker holds it for every ping
    #: answer, so a child forked inside that snapshot would otherwise
    #: hang forever on its first `release`.
    _mode_lock: threading.Lock
    # The nine attributes below did not exist in 4.4.2. Each has a class
    # level default, so an instance that never ran this constructor (a
    # subclass restoring a saved instance dictionary in `__setstate__`,
    # as it could in 4.4.2) reads the idle value instead of raising
    # `AttributeError` on the worker thread or in `release`. The private
    # response client is newer than 4.4.2 as well and is no attribute of
    # the lock at all, see `_response_clients`.
    #: The nonce the liveness check in flight is waiting for, or `None`.
    #: See `_await_own_echo`.
    _expected_ping_nonce: str | None = None
    #: The nonce `_on_channel_message` recorded when the ping of that
    #: check arrived through the held subscription, or `None`.
    _seen_ping_nonce: str | None = None
    #: Where the thread that reads the held subscription leaves the ping
    #: of a fenced-grant confirm for the thread that waits for its echo.
    #: `None` whenever no such confirm waits for its ping, so an idle
    #: lock never has a queue in its state. See `_on_channel_message`.
    _ping_handover: queue.SimpleQueue[dict[str, str]] | None = None
    #: Whether this acquire already warned about a silent foreign
    #: subscriber. See `_warn_foreign_subscribers`.
    _foreign_subscribers_warned: bool = False
    #: Whether the last probe ended inconclusive because the subscriber
    #: count dropped after its ping went out. A drop seen by the count
    #: check before the ping is not recorded. See `_resolve_lock_holders`.
    _probe_saw_departure: bool = False
    #: Probes the current attempt may still run again at once after a
    #: departure. Zero outside `_acquire_attempt`.
    _departure_retries: int = 0
    #: Set by `_resolve_lock_holders` when the attempt should probe again
    #: at once instead of backing off. See `_acquire_attempt`.
    _retry_at_once: bool = False
    #: The deadline of the `acquire` in progress, or `None` outside one.
    #: See `_acquire_attempt`.
    _attempt_deadline: float | None = None
    #: Whether `_probe_and_decide` runs as a retry after a departure. See
    #: `_probe_with_departure_retries`.
    _departure_retry_running: bool = False

    DEFAULT_REDIS_KWARGS: typing.ClassVar[dict[str, typing.Any]] = dict(
        health_check_interval=10,
        decode_responses=True,
    )

    def __init__(
        self,
        channel: str,
        connection: redis.client.Redis | None = None,
        timeout: float | None = None,
        check_interval: float | None = None,
        fail_when_locked: bool | None = False,
        thread_sleep_time: float = DEFAULT_THREAD_SLEEP_TIME,
        unavailable_timeout: float = DEFAULT_UNAVAILABLE_TIMEOUT,
        redis_kwargs: dict[str, typing.Any] | None = None,
        flags: constants.LockFlags = constants.LockFlags.EXCLUSIVE,
        on_lost: typing.Callable[[RedisLock], None] | None = None,
        interrupt_on_lost: bool | None = None,
        subscription_connection_factory: (
            typing.Callable[[], redis.client.Redis] | None
        ) = None,
        self_check_interval: float | None = None,
        fencing: bool = False,
    ) -> None:
        """Configure the lock without touching Redis.

        Nothing is connected, subscribed or published here. The
        constructor only records the configuration, allocates the
        `holder_id` that identifies this instance on the wire, and picks
        the starting `mode`: `RedisLockMode.SHARED` for a reader, or
        `RedisLockMode.PENDING` for a writer, which only becomes
        `RedisLockMode.EXCLUSIVE` once `acquire` succeeds. The first
        contact with Redis happens in `acquire`.

        Every instance gets its own random `holder_id`, so two locks in
        the same process are two independent holders and neither can
        satisfy the other's lock.

        See the class docstring for the argument reference.

        Raises:
            ValueError: `flags` was neither exactly
                `constants.LockFlags.EXCLUSIVE` nor exactly
                `constants.LockFlags.SHARED`. Combinations such as
                ``EXCLUSIVE | NON_BLOCKING`` have no meaning here; use
                `fail_when_locked` for non-blocking behaviour. Also
                raised for a ``self_check_interval`` that is neither
                `None` nor positive.
        """
        # We don't want to close connections given as an argument
        self.close_connection = not connection

        self.thread = None
        self.channel = channel
        self.connection = connection
        self.thread_sleep_time = thread_sleep_time
        self.unavailable_timeout = unavailable_timeout
        self.redis_kwargs = redis_kwargs or dict()
        if flags not in (
            constants.LockFlags.EXCLUSIVE,
            constants.LockFlags.SHARED,
        ):
            raise ValueError(
                'RedisLock flags must contain exactly one of '
                'LockFlags.EXCLUSIVE or LockFlags.SHARED'
            )
        self.flags = flags
        if self_check_interval is not None and self_check_interval <= 0:
            raise ValueError(
                'self_check_interval must be positive or None, got '
                f'{self_check_interval!r}'
            )
        self.self_check_interval = self_check_interval
        self.fencing = fencing
        self.holder_id = uuid.uuid4().hex
        self.writer_elected = False
        self.on_lost = on_lost
        # `None` means "the caller left the choice to the library": the
        # 4.2.0 default of True applies, and the loss that actually
        # triggers an interrupt announces the 5.0.0 default flip. An
        # explicit True or False opts out of that warning.
        self.interrupt_on_lost = (
            True if interrupt_on_lost is None else interrupt_on_lost
        )
        self._interrupt_on_lost_set = interrupt_on_lost is not None
        self.subscription_connection_factory = subscription_connection_factory
        self._subscription_client = None
        self._subscription_pid = None
        # Not an assignment: the response client never passes through a
        # subclass's ``__setattr__``, see `_register_response_client`.
        _register_response_client(self, None)
        # Guarded by the base class's `_state_lock` (created in
        # `super().__init__` below) from the moment a worker thread can
        # exist; only the constructor may assign without holding it.
        self._lock_state = _LockState.IDLE
        self._lost_error = None
        self._next_self_check = 0.0
        self._fence_token = None
        # The nonce the liveness check in flight is waiting for, and the
        # nonce `_on_channel_message` recorded when that check's ping
        # arrived through the held subscription. Every write and every
        # comparison runs under `_state_lock`. The one read outside it
        # is the gate at the top of `_on_channel_message`, which
        # explains why that is safe. See `_await_own_echo`.
        self._expected_ping_nonce = None
        self._seen_ping_nonce = None
        self._ping_handover = None
        self._foreign_subscribers_warned = False
        self._probe_saw_departure = False
        self._departure_retries = 0
        self._retry_at_once = False
        self._attempt_deadline = None
        self._departure_retry_running = False
        # Guards every `mode` and `writer_elected` transition made once
        # a subscription can exist. Only the constructor runs strictly
        # before any worker thread, so only these two assignments above
        # and below skip the lock.
        self._mode_lock = threading.Lock()
        self.mode = (
            RedisLockMode.SHARED
            if flags == constants.LockFlags.SHARED
            else RedisLockMode.PENDING
        )

        for key, value in self.DEFAULT_REDIS_KWARGS.items():
            self.redis_kwargs.setdefault(key, value)

        super().__init__(
            timeout=timeout,
            check_interval=check_interval,
            fail_when_locked=fail_when_locked,
        )

    def _copy_state(self) -> typing.Any:
        """Return this lock's state in the shape ``copy.copy`` uses.

        A subclass's own ``__getstate__`` when it defines one, which is
        what ``__reduce_ex__`` called before `__copy__` existed.
        Otherwise the instance dictionary alone, or a (dictionary, slot
        values) pair when a subclass declares ``__slots__``: the state
        copyreg builds for protocol 2 and above, so a subclass's
        ``__setstate__`` receives what it received before `__copy__`
        existed.
        """
        getstate: typing.Any = getattr(type(self), '__getstate__', None)
        if getstate is not None and getstate is not getattr(
            object, '__getstate__', None
        ):
            own_getstate: typing.Any = getattr(self, '__getstate__')  # noqa: B009
            return own_getstate()
        state: dict[str, typing.Any] = dict(vars(self))
        slots: dict[str, typing.Any] = {
            name: getattr(self, name)
            for name in _slot_names(type(self))
            if hasattr(self, name)
        }
        if slots:
            return state, slots
        return state

    def _refuse_copy_while_active(self) -> None:
        """Raise for a copy of a lock that is acquiring, held or lost.

        Mirrors the transfer guard of `~portalocker.utils.BoundedSemaphore`.
        The default copy of an active lock made a twin that shared the
        subscription, the worker thread and the holder identity, and the
        twin's `release` or garbage collection then tore the original's
        subscription down without the original ever learning it had lost
        the lock.

        Raises:
            TypeError: This lock is active.
        """
        if self.pubsub is not None or self.thread is not None:
            raise TypeError(
                'cannot copy a RedisLock while it is active; release it '
                'first or construct a new one'
            )

    def _detach_twin(self, twin: RedisLock) -> None:
        """Turn a restored twin into an idle holder of its own.

        Every per-holder value the restored state carried over is
        replaced: the `holder_id`, the two Python locks, and whatever
        described a subscription. Only names the twin already has are
        touched, in its instance dictionary or in a slot the restored
        state filled: a subclass that declares ``__slots__`` with one
        of these names keeps the value there, and a twin that kept the
        `holder_id` of the original in a slot was no holder of its own.
        A subclass whose state hooks leave an attribute out gets a twin
        without it, as it did before `__copy__` existed, instead of one
        this method completed behind its back. That holds for a slot
        too: one the restored state left empty stays empty, also when a
        ``__getattr__`` of the class answers for the name, see
        `_slot_is_filled`.

        A connection the original created is the original's to close,
        so the twin drops it. A connection the caller supplied stays
        shared, and so does one the subclass's own ``__setstate__``
        gave the twin.

        Args:
            twin: The lock `_restore_copy_state` just filled.
        """
        restored: dict[str, typing.Any] = vars(twin)
        fresh: dict[str, typing.Any] = {
            'holder_id': uuid.uuid4().hex,
            'writer_elected': False,
            'mode': (
                RedisLockMode.SHARED
                if self.flags == constants.LockFlags.SHARED
                else RedisLockMode.PENDING
            ),
            'thread': None,
            'pubsub': None,
            '_subscription_client': None,
            '_subscription_pid': None,
            '_lock_state': _LockState.IDLE,
            '_lost_error': None,
            '_next_self_check': 0.0,
            '_fence_token': None,
            '_expected_ping_nonce': None,
            '_seen_ping_nonce': None,
            '_ping_handover': None,
            '_foreign_subscribers_warned': False,
            '_state_lock': threading.RLock(),
            '_mode_lock': threading.Lock(),
        }
        _replace_restored_values(twin, restored, fresh)
        if (
            self.close_connection
            and 'connection' in restored
            and restored['connection'] is self.connection
        ):
            restored['connection'] = None
        _register_twin(twin, restored)

    @_default_reduce_path_only
    def __copy__(self) -> RedisLock:
        """Return a fresh idle lock with the same configuration.

        An idle lock copies into an independent lock with its own
        `holder_id`, its own Python locks and no subscription, sharing a
        caller-supplied connection and nothing else that belongs to one
        holder. The state travels the way ``copy.copy`` moved it before
        this method existed: through the subclass's own ``__getstate__``
        and ``__setstate__`` when it has them, slot values included.

        A subclass that defines ``__reduce_ex__`` or ``__reduce__`` does
        not get this method at all. ``copy.copy`` goes through that hook
        instead, for an idle and for a held lock, as it did in 4.4.2
        (see `_DefaultReducePathHook`).

        Returns:
            A new, idle lock.

        Raises:
            TypeError: This lock is active (acquiring, held or lost),
                see `_refuse_copy_while_active`.
        """
        self._refuse_copy_while_active()
        twin: RedisLock = type(self).__new__(type(self))
        _restore_copy_state(twin, self._copy_state())
        self._detach_twin(twin)
        return twin

    @_default_reduce_path_only
    def __deepcopy__(self, memo: dict[int, typing.Any]) -> RedisLock:
        """Return a fresh idle lock with a deep copy of the configuration.

        The state is collected like `__copy__` collects it and then
        deep-copied with ``memo`` before it is restored, which is what
        ``copy.deepcopy`` did for a subclass with its own state hooks
        before this method existed. The twin therefore shares no mutable
        value with the original, and an object the surrounding deep copy
        already copied stays one object in the clone.

        Three values cannot be deep-copied and are handed over as they
        are: the connection and the two Python locks. `_detach_twin`
        then gives the twin locks of its own and drops a connection the
        original created, so only a caller-supplied connection ends up
        shared. A subclass's own ``__copy__`` is never called.

        Like `__copy__`, this method steps aside for a subclass with its
        own ``__reduce_ex__`` or ``__reduce__``.

        Args:
            memo: The memo dictionary of the running deep copy.

        Returns:
            A new, idle lock.

        Raises:
            TypeError: This lock is active (acquiring, held or lost),
                see `_refuse_copy_while_active`.
        """
        self._refuse_copy_while_active()
        twin: RedisLock = type(self).__new__(type(self))
        memo[id(self)] = twin
        # Handed over by reference for the length of the state copy. An
        # entry the surrounding deep copy made already wins, and the
        # entries added here are removed again, so nothing outside this
        # lock's state sees them.
        seeded: list[int] = []
        for name in ('connection', '_state_lock', '_mode_lock'):
            value: typing.Any = vars(self).get(name)
            if value is not None and id(value) not in memo:
                memo[id(value)] = value
                seeded.append(id(value))
        try:
            state: typing.Any = copy.deepcopy(self._copy_state(), memo)
        finally:
            for key in seeded:
                del memo[key]
        _restore_copy_state(twin, state)
        self._detach_twin(twin)
        return twin

    def _after_fork_in_child(self) -> None:
        """Become a distinct holder in a freshly forked child.

        The parent's `holder_id` names the parent's subscription on the
        wire (its connection name, its ping replies, its self-check
        echoes). A child that kept it would satisfy the parent's
        self-check and collapse into the parent in every probe, so the
        child draws its own identity before it runs any Python code.
        The inherited subscription, if any, still belongs to the parent
        and is only dropped, never torn down, by the child (see
        `_in_subscribing_process`).

        A confirm that waited for its ping in the parent at the moment
        of the fork belongs to a thread the child does not have, so the
        child drops the hand-over of that ping as well.
        """
        self.holder_id = uuid.uuid4().hex
        self._ping_handover = None

    def get_connection(self) -> redis.client.Redis:
        """Return the Redis connection, creating one on first use.

        A connection handed to the constructor is returned unchanged and
        is never closed by this class; the caller owns it. A connection
        created here is owned by the lock, is built from `redis_kwargs`
        (with `DEFAULT_REDIS_KWARGS` filled in), and is closed by
        `release`, after which the next call creates a fresh one.

        Returns:
            The connection every command from this lock is issued on.
        """
        if not self.connection:
            self.connection = redis.client.Redis(**self.redis_kwargs)

        return self.connection

    def _get_pubsub(
        self,
        connection: redis.client.Redis,
    ) -> redis.client.PubSub:
        """Typed wrapper for `Redis.pubsub()`.

        redis-py annotates the method from 8.2 on. The call goes
        through a name typed ``Any``, which needs no ignore before that
        release and leaves no redundant cast after it.
        """
        untyped: typing.Any = typing.cast('typing.Any', connection)
        pubsub: redis.client.PubSub = untyped.pubsub()
        return pubsub

    def _fork_reinit_locks(
        self,
    ) -> tuple[threading.Lock | threading.RLock, ...]:
        """Report the Python locks a forked child must reinitialize.

        Adds `_mode_lock` to the base class's state lock: the worker
        thread takes it for every ping snapshot and `acquire` for every
        promotion, so a fork landing inside either scope hands the
        child a lock owned by a thread that does not exist there, and
        the child's `release` (or garbage collection) would block on it
        forever. The after-fork hook resets each lock separately and
        never acquires them, so the no-path-holds-both-locks invariant
        between the state lock and the mode lock is untouched.

        Returns:
            The state lock and the mode lock.
        """
        return (*super()._fork_reinit_locks(), self._mode_lock)

    def _get_subscriber_count(self, connection: redis.client.Redis) -> int:
        """Get the subscriber count for our channel."""
        return connection.pubsub_numsub(self.channel)[0][1]

    def _max_frame_chars(self) -> int:
        """Return the largest frame this lock will try to decode.

        A ping carries its response channel, ``<channel>-<32 hex>``, and
        ``json.dumps`` escapes it: a quote or a backslash costs two
        characters, a control character or a non-ASCII character up to
        six, and a character outside the Basic Multilingual Plane
        twelve. A fixed bound therefore made the holder of a long
        channel drop the honest pings of its own protocol, while 4.4.2
        answered a channel of any length. The bound is the fixed
        `_MAX_FRAME_CHARS` allowance plus the channel name as JSON
        writes it, so no frame this lock or a peer on the same channel
        publishes for the protocol can exceed it, and a frame far
        beyond it is still dropped unread.

        Computed from the live `channel` on every call instead of once
        in the constructor, because a channel assigned afterwards, or a
        subclass that restores its state without the constructor, must
        get the bound of the channel it actually uses. The ``str()``
        mirrors the f-string that builds the response channel, so the
        bound never raises on the worker thread.

        Returns:
            The bound in characters or bytes, for `_decode_frame`.
        """
        return _MAX_FRAME_CHARS + len(json.dumps(str(self.channel)))

    def _on_channel_message(self, message: dict[str, str]) -> None:
        """Note a liveness check's ping, then run `channel_handler`.

        This is the callback `_start_subscription` registers, so it
        runs for every message the held subscription delivers, on
        whichever thread reads that subscription. It does one thing of
        its own before it hands the frame to the public hook: while a
        self-check or a fenced-grant confirm of this lock is waiting
        for its ping (see `_await_own_echo`), it records that ping's
        nonce in `_seen_ping_nonce`. That record is the local evidence
        `_is_own_probe_reply` requires, and no other client can create
        it, because only a frame that arrived through the held
        subscription reaches this method.

        The evidence is gathered here and not in `channel_handler`
        because that method is a public hook. A subclass may replace
        it without calling ``super()``, as it could in 4.4.2, to
        publish its own reply, and its lock must still pass the
        self-check and win a fenced acquire.

        Without a check in flight the frame is not decoded here at
        all, so a lock without ``self_check_interval`` and without
        ``fencing`` pays one attribute read per message. That read
        takes no lock on purpose: `_state_lock` stays off the path
        every ping answer takes, and a stale `None` cannot lose a
        nonce, because `_await_own_echo` stores the expected nonce
        before it publishes the ping that carries it.

        The ping of a fenced-grant confirm is published by the
        acquiring thread and read here by the worker, and both use the
        pool of the caller. An answer published from here would ask
        that pool for a connection while the PUBLISH of the ping still
        has one out, and would itself still have one out when the echo
        is read and `acquire` returns. A pool of one that raises at its
        limit then fails the worker, or the first command of the
        application after the grant, where 4.4.2 sent no ping at all.
        So this method does not run the hook for that one ping. It
        leaves the message in `_ping_handover` for the thread that
        waits for the echo, which runs the hook after its own PUBLISH
        has returned (see `_answer_handed_ping`), and goes back to
        reading. It never waits for that thread, so the pings of other
        clients are answered while the confirm is in flight. The
        hand-over is taken with the first frame that carries the nonce
        and a confirm has one hand-over, so a copy of the ping that
        another client publishes gets the hook here like any other
        message. A self-check has no hand-over: the thread that waits
        for its echo is the one that reads the ping here.

        Args:
            message: A redis-py pubsub message from the lock channel.
        """
        handover: queue.SimpleQueue[dict[str, str]] | None = None
        if self._expected_ping_nonce is not None:
            data: dict[str, typing.Any] | None = _decode_frame(
                message.get('data'),
                self._max_frame_chars(),
            )
            nonce: typing.Any = None if data is None else data.get('nonce')
            if isinstance(nonce, str):
                with self._state_lock:
                    # Only the nonce a check of this lock is waiting
                    # for is recorded: any client can publish pings
                    # with nonces of its own, and letting those
                    # overwrite the record would erase the evidence a
                    # passing check already earned.
                    if nonce == self._expected_ping_nonce:
                        self._seen_ping_nonce = nonce
                        # Taken with the ping, so a second frame that
                        # carries the nonce finds no hand-over.
                        handover = self._ping_handover
                        self._ping_handover = None
        if handover is None:
            self.channel_handler(message)
        else:
            # Never blocks: the queue has no bound.
            handover.put(message)

    def channel_handler(self, message: dict[str, str]) -> None:
        """Answer a liveness ping with this holder's record.

        Called by `_on_channel_message`, the callback
        `_start_subscription` registers, so it runs on the
        `PubSubWorkerThread` for every message published to `channel`.
        The one exception is the ping of this lock's own fenced-grant
        confirm, which gets its one call on the thread that called
        `acquire` (see `_answer_handed_ping`), or none when that
        attempt ended first.
        Anything that is not a JSON object with a non-empty
        ``response_channel`` string is ignored, which keeps unrelated
        traffic on the channel harmless.

        This is a public hook. A subclass may wrap it or replace it
        outright, as long as its replacement still publishes a record
        with this lock's `holder_id` on the response channel a ping
        names. Nothing the lock relies on for its own liveness checks
        happens in here.

        The reply is published on the private response channel the prober
        asked for and carries `holder_id`, the *current* `mode`,
        `REDIS_LOCK_PROTOCOL_VERSION` and an ``elected`` boolean
        mirroring `writer_elected`. A ping that carries a string
        ``nonce`` gets it echoed in the reply, which is how the pings of
        a self-check and of a fenced-grant confirm are told apart from
        ordinary probe pings on the wire. Answering with the live mode rather
        than a stored one is what makes the protocol truthful: a writer
        that is still `RedisLockMode.PENDING` says so, and a probe
        therefore learns the state as it was at the moment it asked. The
        ``elected`` field is how an incumbent stays visible while it
        waits for readers to drain: later writers defer to an advertised
        election instead of rerunning the id sort against it (see
        `_writer_is_elected`). Records still carry protocol version 1,
        so portalocker 4.0 and 4.1 parse them unchanged and simply
        ignore the extra key.

        The ``(holder_id, mode, elected)`` triple is snapshotted under
        `_mode_lock`, the lock every promotion takes, and published
        outside it so no network I/O runs under the lock. That
        serializes each answer against promotions: an answer either
        completes its snapshot before a promotion starts or observes the
        promoted state, and it can never read `mode` halfway through a
        transition. An answer snapshotted just before a promotion still
        truthfully reports the older mode. The prober's own count checks
        are what invalidate a decision built on such an answer.

        A probing lock is subscribed to its own channel, so it answers
        its own ping and appears in its own holder list.

        Args:
            message: A redis-py pubsub message. Only messages of type
                ``message`` are answered; subscribe confirmations and
                other control frames are dropped.
        """
        if message.get('type') != 'message':
            return

        data_dict: dict[str, typing.Any] | None = _decode_frame(
            message.get('data'),
            self._max_frame_chars(),
        )
        if data_dict is None:
            logger.debug('Invalid Redis lock message: %r', message)
            return
        response_channel: typing.Any = data_dict.get('response_channel')
        if not isinstance(response_channel, str) or not response_channel:
            return
        # A self-check ping carries a nonce, echoed in the reply below.
        # The local record of having seen it is `_on_channel_message`'s.
        nonce: typing.Any = data_dict.get('nonce')

        connection: redis.client.Redis | None = self.connection
        if connection is None:
            # The connection must outlive every worker thread, so this is
            # unreachable unless a teardown raced the handler. Dropping
            # the ping makes this holder look unavailable to the prober,
            # which is recoverable; raising here would land in
            # `_on_worker_exception`, which classifies it as a loss for
            # a held lock (killing this holder's own subscription over a
            # ping it could simply have dropped) or as a burnt attempt
            # for a waiter. An `assert` would also be stripped under -O
            # and degrade into an `AttributeError` with the same
            # escalation.
            logger.error(
                'Redis lock %s cannot answer ping: connection is closed',
                self.holder_id,
            )
            return
        with self._mode_lock:
            holder_id: str = self.holder_id
            mode: RedisLockMode = self.mode
            elected: bool = self.writer_elected
        reply: dict[str, typing.Any] = {
            'holder_id': holder_id,
            'mode': mode.value,
            'protocol': REDIS_LOCK_PROTOCOL_VERSION,
            'elected': elected,
        }
        if isinstance(nonce, str):
            reply['nonce'] = nonce
        connection.publish(response_channel, json.dumps(reply))

    @property
    def client_name(self) -> str:
        """Name given to this holder's subscriber connection.

        `_make_subscription_client` sets this as the connection-level
        ``client_name`` of the dedicated subscription client, so the
        name is part of the handshake of the connection that actually
        holds the subscription and shows up against it in ``CLIENT
        LIST``. `_kill_unavailable_locks` reads it back the other way
        around: a listed connection whose name carries a `holder_id`
        that did not answer the last ping belongs to a crashed holder,
        and killing it releases the lock.

        Returns:
            `legacy_client_name` with this instance's `holder_id`
            appended.

        Example:
            >>> from portalocker import redis
            >>> lock = redis.RedisLock('some_channel')
            >>> lock.client_name == f'some_channel-lock-{lock.holder_id}'
            True
        """
        return f'{self.legacy_client_name}-{self.holder_id}'

    @property
    def legacy_client_name(self) -> str:
        """Connection name used by portalocker 3.2.0 and older.

        Up to and including portalocker 3.2.0 every holder on a channel
        named its connection ``<channel>-lock``, with no per-holder
        suffix, and answered a ping with a bare timestamp string instead
        of a record. Shared locks need holders to be individually
        identifiable, so 4.0.0 appended `holder_id` to the name (see
        `client_name`) and replaced the timestamp with a JSON record.

        The old name is still recognised so that a 4.0.0 holder sharing a
        channel with an older one stays correct: an old reply is recorded
        as a single legacy `RedisLockMode.EXCLUSIVE` holder, which blocks
        readers and writers alike, and an old connection that stops
        answering is still reaped by name.

        One legacy mix stays unresolvable, because legacy holders are
        indistinguishable by name: with one live and one crashed 3.2.0
        holder on the same channel, the live reply spares every legacy
        connection from reaping, so waiters stay blocked until the
        crashed holder's TCP connection dies on its own.

        Returns:
            The unsuffixed ``<channel>-lock`` name.

        Example:
            >>> from portalocker import redis
            >>> redis.RedisLock('some_channel').legacy_client_name
            'some_channel-lock'
        """
        return f'{self.channel}-lock'

    def _timeout_generator(
        self, timeout: float | None, check_interval: float | None
    ) -> typing.Iterator[int]:
        """Yield once per attempt until the deadline passes.

        Overrides `utils.LockBase._timeout_generator` because a Redis
        retry loop has different needs from a filesystem one:

        - The first yield is immediate, so an uncontended acquire makes
          its first attempt without waiting out an interval. The poll
          loops driven by this generator do not busy-spin as a result:
          their ``get_message(timeout=...)`` calls already block for
          the check interval when no message is waiting.
        - Every interval between attempts is scaled by a random factor
          in ``[0.5, 1.5)``. Contenders that started together would
          otherwise retry in lockstep and keep colliding round after
          round; the jitter spreads them out so one of them gets a
          clean probe.
        - The deadline is taken from `time.monotonic`, so adjusting the
          system clock mid-wait cannot stretch or cut short a timeout.

        Like the base class it always yields at least once, even with a
        zero or negative timeout, so ``fail_when_locked`` still makes one
        real attempt rather than failing without asking.

        Args:
            timeout: Seconds to keep yielding for. `None` means zero,
                which still yields exactly once.
            check_interval: Base seconds to sleep between attempts.
                `None` or a non-positive value falls back to
                `thread_sleep_time`.

        Yields:
            A constant ``0``. Unlike the base class this is not an
            attempt counter; callers iterate for the timing alone.
        """
        if timeout is None:
            timeout = 0.0
        if check_interval is None:
            check_interval = self.thread_sleep_time
        effective_interval: float = (
            check_interval if check_interval > 0 else self.thread_sleep_time
        )
        deadline: float = time.monotonic() + timeout
        yield 0
        while True:
            remaining: float = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(
                min(effective_interval * (0.5 + random.random()), remaining)
            )
            # Probe callers must drain replies received during this final
            # sleep. The acquisition loop separately rejects late retries.
            yield 0

    def _make_subscription_client(
        self,
        connection: redis.client.Redis,
    ) -> redis.client.Redis:
        """Build the dedicated client the subscription will live on.

        The subscription is the lock, so its connection follows a
        stricter policy than the command connection (#137):

        - ``retry=Retry(NoBackoff(), 0, supported_errors=())``. redis-py
          wraps every pubsub read in the connection's retry policy, and
          its failure callback reconnects *before* the retry budget is
          checked, so even ``retries=0`` resurrects the connection once.
          A reconnected pubsub resubscribes with its handlers intact,
          which silently re-acquires a lock this holder may have lost to
          somebody else in the meantime. Only an empty
          ``supported_errors`` tuple makes the retry machinery catch
          nothing at all, so a dead socket kills the subscription with
          zero reconnects and the worker reports the loss instead.
          ``retry_on_error`` and ``retry_on_timeout`` are cleared too,
          because redis-py merges them back into the retry policy's
          supported errors.
        - ``client_name`` at the connection level, so the name is part
          of the handshake rather than a separately sent command.
        - ``protocol=2`` with the maintenance-notification kwargs
          stripped, because RESP3 maintenance notifications drive a
          second reconnect path in redis-py's pubsub that ignores the
          retry policy entirely.
        - Decoded responses, because `channel_handler` compares the
          decoded channel name and payload.

        ``health_check_interval`` is deliberately *not* overridden: the
        subscription inherits whatever the command connection uses, as
        it did when both lived on one connection. A lock-created
        connection carries the `DEFAULT_REDIS_KWARGS` value of ten
        seconds through the clone, and a caller-supplied connection
        keeps the caller's choice, which is what the module docs ask
        them to set. Forcing the lock's default onto a connection whose
        owner chose otherwise also has a nasty failure mode on
        fakeredis: its ``read_response`` never advances redis-py's
        ``next_health_check`` clock, so any non-zero interval makes the
        worker send a health-check ``PING`` on every ``get_message``
        poll (on the order of 100k per second), and the spinning worker
        starves the command connection's ``PUBSUB NUMSUB`` for tens of
        milliseconds.

        The client is built on a fresh connection pool cloned from the
        command connection's pool (same connection class, same
        connection arguments, the overrides above applied), never by
        mutating a pooled connection: a mutated connection would go back
        into the caller's pool on release and hand some later, unrelated
        command a zero-retry connection named like a lock holder, which
        the reaper would then kill. Cloning the pool works for both a
        connection the lock created itself and one the caller supplied,
        including one built around a custom pool.

        Args:
            connection: The command connection to derive the
                subscription client from. Only its pool's class and
                connection arguments are read; the connection itself is
                not touched.

        Returns:
            A client owned by this lock, with
            `subscription_connection_factory` taking precedence over the
            derivation when the caller supplied one.

        Raises:
            ~portalocker.exceptions.LockException: The pool could not be
                cloned, typically because an exotic pool class takes
                constructor arguments this derivation does not know
                about, or because a cluster-style client carries no
                connection pool at all. The message points at
                `subscription_connection_factory`, which exists for
                exactly that situation.
        """
        if self.subscription_connection_factory is not None:
            return self.subscription_connection_factory()

        try:
            pool: redis.connection.ConnectionPool = connection.connection_pool
            # `get_connection_kwargs` is annotated as a bare Dict in
            # redis-py; the cast restores the real shape.
            connection_kwargs: dict[str, typing.Any] = typing.cast(
                'dict[str, typing.Any]',
                connection.get_connection_kwargs(),
            )
            subscription_kwargs: dict[str, typing.Any] = {
                key: value
                for key, value in connection_kwargs.items()
                # The maintenance-notification machinery is RESP3-only
                # and rejects (or bypasses) the RESP2 zero-retry setup
                # below.
                if 'maint' not in key and key != 'connection_class'
            }
            subscription_kwargs.update(
                retry=redis.retry.Retry(
                    redis.backoff.NoBackoff(),
                    retries=0,
                    supported_errors=(),
                ),
                retry_on_error=[],
                retry_on_timeout=False,
                client_name=self.client_name,
                protocol=2,
                decode_responses=True,
                # A frame that is not UTF-8 would otherwise raise
                # UnicodeDecodeError inside redis-py's read, on the
                # worker thread, and be classified as a lost lock. With
                # replacement it reaches `channel_handler`, which drops
                # it like any other non-record.
                encoding_errors='replace',
            )
            subscription_pool: redis.connection.ConnectionPool = type(pool)(
                connection_class=pool.connection_class,
                **subscription_kwargs,
            )
        except (TypeError, AttributeError) as error:
            # TypeError: an exotic pool class rejects the clone kwargs.
            # AttributeError: a cluster-style client carries no
            # connection pool at all.
            raise exceptions.LockException(
                exceptions.LockException.LOCK_FAILED,
                'RedisLock could not derive a subscription client from '
                f'a {type(connection).__name__} connection; pass '
                'subscription_connection_factory to build one yourself',
            ) from error
        return redis.client.Redis(connection_pool=subscription_pool)

    def _get_response_client(
        self,
        connection: redis.client.Redis,
    ) -> redis.client.Redis:
        """Return the client that probe and self-check replies are read on.

        Every reply arrives on a response channel any client of the
        server can publish to, and a strict command connection raises
        ``UnicodeDecodeError`` from inside the read for a frame that is
        not UTF-8; worse, redis-py's pure-python parser then stays in
        error for every later read on that connection. The replies are
        therefore read on a client derived from the command
        connection's pool, exactly like `_make_subscription_client`
        derives the subscription client, with ``decode_responses=True``
        and ``encoding_errors='replace'`` so an undecodable frame
        decodes to replacement characters and is dropped as a
        non-record by the parser. The client is built once per lock,
        shared by every probe and self-check, and closed by `release`.

        The client is kept in `_response_clients` under this lock's
        identity, and is read back with `_registered_response_client`
        and stored with `_register_response_client`. The lock has no
        attribute for it, as 4.4.2 had none, so the name
        ``_response_client`` stays free for a subclass to use.

        The pool under the client is another matter. For a connection
        the caller supplied it is the one reply pool of the caller's
        pool, shared by every lock on it and kept for as long as the
        caller's pool lives, so that only the first hold on a client
        builds a connection object for its replies (see
        `_response_pools`). A lock that built its own connection, and a
        caller's pool that takes no weak reference, get a reply pool of
        their own that goes with the client.

        What a reply pool serves depends on what the caller's pool does
        at its limit. For a pool that raises there, a ``ConnectionPool``
        that is no ``BlockingConnectionPool``, the reply pool has the
        limit of the library (`_REPLY_POOL_LIMIT`), which is far above
        the reply waits one process has open at the same moment, so no
        reply wait raises because of the others. For a pool that waits
        there, the reply pool has the wait and the queue class of the
        caller's pool, and as many connections as the larger of two
        limits: the caller's, and the one its class gives a pool by
        itself. So such a pool serves the reply waits it was sized for,
        as it did when 4.4.2 read the replies on that pool itself (see
        `_derive_response_pool`).

        A pool the derivation cannot clone (an exotic pool class, a
        cluster-style client without a pool) falls back to the command
        connection itself, which is what portalocker 4.4.2 read replies
        on, so such a setup loses nothing it had.

        Args:
            connection: The command connection to derive from.

        Returns:
            The tolerant response client, or ``connection`` when none
            could be derived.
        """
        with self._state_lock:
            registered: redis.client.Redis | None = (
                _registered_response_client(self)
            )
            if registered is not None:
                return registered
        own_connection: bool = self.close_connection
        shared_pool: redis.connection.ConnectionPool | None = None
        try:
            pool: redis.connection.ConnectionPool = connection.connection_pool
            caller_kwargs: dict[str, typing.Any] = {
                key: value
                for key, value in typing.cast(
                    'dict[str, typing.Any]',
                    connection.get_connection_kwargs(),
                ).items()
                if 'maint' not in key and key != 'connection_class'
            }
            limits: dict[str, typing.Any] = _caller_pool_limits(pool)
            derive: typing.Callable[[], redis.connection.ConnectionPool] = (
                functools.partial(
                    _derive_response_pool,
                    functools.partial(
                        type(pool),
                        connection_class=pool.connection_class,
                        **{
                            **caller_kwargs,
                            'decode_responses': True,
                            'encoding_errors': 'replace',
                            'protocol': 2,
                        },
                    ),
                    limits,
                )
            )
            if not own_connection:
                shared_pool = _shared_response_pool(
                    pool,
                    {**limits, **caller_kwargs},
                    derive,
                )
            response_pool: redis.connection.ConnectionPool = (
                derive() if shared_pool is None else shared_pool
            )
        except (TypeError, AttributeError):
            return connection
        response_client: redis.client.Redis = redis.client.Redis(
            connection_pool=response_pool,
        )
        with self._state_lock:
            existing: redis.client.Redis | None = _registered_response_client(
                self
            )
            if existing is None:
                _register_response_client(self, response_client)
                return response_client
        # Another thread derived one first, so keep that one. A pool of
        # this lock's own is unused and goes with the client, the pool
        # the locks on a caller's connection share is left alone.
        response_client.close()
        if shared_pool is None:
            response_pool.disconnect()
        return existing

    def _close_response_client(
        self,
        first_error: Exception | None,
    ) -> Exception | None:
        """Close the response client, folding failures like the rest.

        The pool of the client is deliberately not disconnected. Its
        only connections are those of reply subscriptions, and each of
        them is disconnected by the ``close`` of its own subscription,
        in the ``finally`` of `_collect_lock_holders` and
        `_await_own_echo`. A connection still in use at this point
        therefore belongs to a probe in flight on another thread, of
        this lock object or of another lock on the same caller's pool,
        which reads its replies on the same pool (see
        `_response_pools`). Disconnecting the pool took that connection
        away under its read: the replies to the ping were lost, and the
        read raised whatever the connection class raises on a closed
        socket, out of ``probe`` or ``acquire``. On 4.4.2 the replies
        were read on a connection of the caller's own pool, which a
        ``release`` on another thread left alone. Such a probe now
        finishes on the client it started with and closes its own
        connection, and the next probe of this lock derives a new
        client.
        """
        with self._state_lock:
            response_client: redis.client.Redis | None = (
                _registered_response_client(self)
            )
            _register_response_client(self, None)
        if response_client is not None:
            try:
                response_client.close()
            except Exception as error:
                first_error = _keep_first_error(first_error, error)
        return first_error

    def _start_subscription(
        self,
        connection: redis.client.Redis,
    ) -> None:
        """Subscribe to the lock channel and start the keep-alive thread.

        This is where the lock comes into existence. Once the
        subscription is live this process is counted by ``PUBSUB
        NUMSUB``, answers pings through `channel_handler`, and stays a
        holder for exactly as long as the connection survives.

        The order of operations matters:

        1. The subscription gets its own client (see
           `_make_subscription_client`): connection-level
           ``client_name`` so the connection that actually holds the
           subscription is the one `_kill_unavailable_locks` finds in
           ``CLIENT LIST``, and a zero-reconnect retry policy so a
           revoked subscription dies loudly instead of resurrecting
           itself. The command connection is left completely alone.
        2. The subscription is registered with `_on_channel_message` as
           its callback, which hands every frame to `channel_handler`,
           so pings are answered from now on.
        3. The server's subscribe confirmation is drained here, on the
           calling thread, before the worker thread exists (see
           `_wait_for_subscribe_confirmation`). Processing it proves the
           server registered the subscription, so the ``PUBSUB NUMSUB``
           that `acquire` runs next is guaranteed to count this holder.
           Without that proof a delayed ``SUBSCRIBE`` would let `acquire`
           read ``subscribers == 1`` while another holder exists and take
           the uncontended fast path against a contended channel.
        4. A `PubSubWorkerThread` starts reading, with
           `_on_worker_exception` registered as its exception handler,
           so any failure of the reader - `BaseException` included -
           lands in the loss classifier instead of dying with the
           thread. It is a daemon thread: an unreleased lock must never
           keep the interpreter alive, and since losing the connection
           *is* releasing the lock, dying at process exit is the
           correct behaviour rather than a leak.

        Any failure rolls the whole thing back through `_unsubscribe`
        before re-raising, leaving `pubsub` as `None`. Without that
        rollback a failed `acquire` would leave half a subscription
        behind and the already-active guard at the top of `acquire`
        would refuse every later retry on the same object. The rollback
        deliberately keeps the command connection: `acquire` retries a
        transient failure on that same connection, and closing a
        lock-created connection here would leave the retry holding a
        subscription whose ping handler has nothing left to answer on
        (the terminal cleanup for errors that do propagate lives in
        `_try_subscribe`). A rollback that fails as well - usually the
        same dead Redis that broke the subscribe - is logged rather
        than raised, so the original error is what propagates.

        A leftover `_lost_error` from a worker that died during the
        previous teardown is cleared before subscribing, so the fresh
        attempt cannot be refused by `_confirm_held` over a failure
        that belonged to a subscription which no longer exists. The
        current pid is recorded as `_subscription_pid`, which is what
        lets a later teardown detect that it runs in a forked child.

        Args:
            connection: The command connection the subscription client
                is derived from.

        Raises:
            ~portalocker.exceptions.LockException: The server did not
                confirm the subscription within `unavailable_timeout`
                seconds, raised after the rollback.
            Exception: Anything the Redis client raises while
                connecting, subscribing or starting the thread,
                re-raised unchanged after the rollback. `acquire`
                treats a ``redis_exceptions.ConnectionError`` or
                ``redis_exceptions.TimeoutError`` from here as one
                failed attempt and retries within its timeout budget.
        """
        with self._state_lock:
            self._lost_error = None
        subscription_client: redis.client.Redis = (
            self._make_subscription_client(connection)
        )
        self._subscription_client = subscription_client
        self._subscription_pid = os.getpid()
        pubsub: redis.client.PubSub = self._get_pubsub(subscription_client)
        self.pubsub = pubsub
        try:
            pubsub.subscribe(**{self.channel: self._on_channel_message})
            self._wait_for_subscribe_confirmation(pubsub)
            # A daemon thread so an unreleased lock can never block
            # interpreter exit; losing the connection releases the lock by
            # design, which is exactly what process exit should do.
            self.thread = PubSubWorkerThread(
                pubsub,
                sleep_time=self.thread_sleep_time,
                daemon=True,
                exception_handler=self._on_worker_exception,
                # No tick at all without an interval, so the default
                # read loop stays byte-for-byte what it always was.
                tick=(
                    self._self_check_tick
                    if self.self_check_interval is not None
                    else None
                ),
            )
            self.thread.start()
        except Exception:
            # The subscribe or thread start failure is the error worth
            # reporting. A rollback that fails as well is logged so it
            # cannot replace the original cause.
            try:
                self._unsubscribe()
            except Exception:
                logger.warning(
                    'Redis lock %s failed to roll back a broken subscription',
                    self.holder_id,
                    exc_info=True,
                )
            raise

    def _wait_for_subscribe_confirmation(
        self,
        pubsub: redis.client.PubSub,
    ) -> None:
        """Block until the server confirms the channel subscription.

        Redis sends a ``subscribe`` frame after it has registered the
        subscription, so reading that frame here establishes a
        happens-before edge: any command issued afterwards - in
        particular the ``PUBSUB NUMSUB`` in `acquire` - runs against a
        server that already counts this holder. This wait replaces the
        ``time.sleep(0.01)`` that used to stand in for it, which bounded
        nothing: a single TCP retransmit delays a ``SUBSCRIBE`` far
        longer than 10ms.

        Note that redis-py's ``PubSub.subscribed`` is no substitute: it
        is set the moment the ``SUBSCRIBE`` command is *sent*, not when
        the server confirms it.

        A ping that arrives while draining is not lost: ``get_message``
        dispatches it to the registered callback, and through it to
        `channel_handler`, and returns `None`, so the
        loop keeps waiting for the confirmation frame while the ping is
        answered as usual.

        Args:
            pubsub: The freshly subscribed pubsub to read frames from,
                before any worker thread consumes them invisibly.

        Raises:
            ~portalocker.exceptions.LockException: No confirmation
                arrived within `unavailable_timeout` seconds. Proceeding
                without it would reopen the miscount this wait exists to
                prevent, so the subscription attempt fails instead.
        """
        check_interval: float = min(
            self.thread_sleep_time,
            self.unavailable_timeout / 10,
        )
        deadline: float = time.monotonic() + self.unavailable_timeout
        first: bool = True
        while first or time.monotonic() < deadline:
            first = False
            confirmation: dict[str, typing.Any] | None = _read_frame(
                pubsub,
                check_interval,
            )
            if confirmation and confirmation.get('type') == 'subscribe':
                return
        raise exceptions.LockException(
            exceptions.LockException.LOCK_FAILED,
            'Redis did not confirm the lock channel subscription within '
            f'{self.unavailable_timeout} seconds',
        )

    def _on_worker_exception(
        self,
        error: BaseException,
        pubsub: redis.client.PubSub,
        worker: redis.client.PubSubWorkerThread,
    ) -> None:
        """Classify a keep-alive worker failure and escalate a loss.

        Registered as the redis-py ``exception_handler`` of the worker
        thread, so it runs *on* that thread for anything the reader
        raises, `BaseException` included (redis-py catches that wide
        deliberately, and a `KeyboardInterrupt` landing on the worker
        must not vanish either). `PubSubWorkerThread.run` additionally
        routes anything that escapes the handler itself back in here, so
        a bug in this method still ends in the classifier on its second
        pass instead of dying silently (#141).

        One caller is not the worker. An `Exception` out of
        `channel_handler` for the ping of a fenced-grant confirm is
        handed in on the thread that called `acquire`, where that hook
        runs (see `_answer_handed_ping`). This method therefore must
        not assume the thread it is called on. That caller holds no
        lock, like the worker, and hands the error in when the lock
        still had the worker of the attempt a moment before. The error
        can still arrive for a hold of another thread on the same
        object: one that raced `acquire` and was granted on the worker
        of this attempt, or one that finished a `release` and a whole
        new `acquire` in that moment (see `_answer_handed_ping`).

        What happens depends on where the lock is in its lifecycle,
        decided under `_state_lock`:

        - `_LockState.HELD`: the lock is lost. The state moves to
          `_LockState.LOST`, the error is recorded for
          :exc:`~portalocker.exceptions.LockLostError`, `on_lost` fires, and
          when `interrupt_on_lost` is set the main thread is
          interrupted. Connection errors log as an error without a
          traceback (an expected lifecycle event, just a bad one),
          anything else logs with the traceback because it is a handler
          or library bug.
        - Any other state: the failure is scoped to the running acquire
          attempt. It is recorded so `acquire` notices, logged as a
          warning, and nothing escalates - a waiter that loses its
          subscription simply retries (#141).
        - `_LockState.LOST` already: a second failure from the same
          teardown (usually the ``pubsub.close()`` after the loop dying
          on the same dead socket). The first error is kept and the
          repeat is logged at debug level.

        The worker is always told to stop, which makes redis-py's read
        loop exit and close the pubsub.

        Args:
            error: What the reader (or a previous pass of this handler)
                raised.
            pubsub: The pubsub the worker was reading; unused, part of
                the redis-py handler signature.
            worker: The worker thread to stop.
        """
        del pubsub  # Part of the redis-py handler signature only.
        with self._state_lock:
            already_lost: bool = self._lock_state is _LockState.LOST
            if self._lost_error is None:
                self._lost_error = error
            was_held: bool = self._lock_state is _LockState.HELD
            if was_held:
                self._lock_state = _LockState.LOST
        worker.stop()
        if already_lost:
            logger.debug(
                'Redis lock %s worker raised again after the loss was '
                'recorded: %r',
                self.holder_id,
                error,
            )
            return
        connection_lost: bool = isinstance(error, _CONNECTION_LOSS_ERRORS)
        if was_held:
            if connection_lost:
                logger.error(
                    'Redis lock %s lost its subscription connection while '
                    'holding channel %r: %r',
                    self.holder_id,
                    self.channel,
                    error,
                )
            else:
                logger.error(
                    'Redis lock %s worker failed while holding channel %r, '
                    'the lock is lost',
                    self.holder_id,
                    self.channel,
                    exc_info=error,
                )
            self._fire_on_lost()
            if self.interrupt_on_lost:
                # The interrupt goes first: users who escalate
                # DeprecationWarning to an error would otherwise lose
                # the documented interrupt to their warning filter.
                _thread.interrupt_main()
                if not self._interrupt_on_lost_set:
                    # stacklevel 1 on purpose: this runs on the worker
                    # thread, where the caller frames belong to
                    # redis-py's read loop, so pointing higher would
                    # attribute the warning to redis-py. The message
                    # names the lock and channel instead.
                    warnings.warn(
                        f'portalocker.RedisLock on channel '
                        f'{self.channel!r} lost a held lock and '
                        'interrupted the main thread because '
                        'interrupt_on_lost defaults to True in '
                        'portalocker 4.2. portalocker 5.0.0 flips that '
                        'default to False; pass interrupt_on_lost '
                        'explicitly to keep or drop the interrupt.',
                        DeprecationWarning,
                        stacklevel=1,
                    )
        elif connection_lost:
            logger.warning(
                'Redis lock %s lost its subscription while waiting for '
                'channel %r, the attempt is retried: %r',
                self.holder_id,
                self.channel,
                error,
            )
        else:
            logger.warning(
                'Redis lock %s worker failed while waiting for channel %r, '
                'the attempt is retried',
                self.holder_id,
                self.channel,
                exc_info=error,
            )

    def _fire_on_lost(self) -> None:
        """Invoke the `on_lost` callback, containing whatever it raises.

        Runs on the worker thread as part of the HELD to LOST
        transition. A callback failure must not break that transition,
        the main-thread interrupt that follows it, or the thread
        teardown around it, so anything the callback raises - including
        a `BaseException` such as `SystemExit`, which would otherwise
        skip the interrupt and redis-py's post-loop ``pubsub.close()`` -
        is logged with its traceback and swallowed.
        """
        callback: typing.Callable[[RedisLock], None] | None = self.on_lost
        if callback is None:
            return
        try:
            callback(self)
        except BaseException:  # noqa: BLE001
            logger.exception(
                'Redis lock %s on_lost callback failed',
                self.holder_id,
            )

    def _self_check_tick(self, held_pubsub: redis.client.PubSub) -> None:
        """Run one due self-check, or nothing at all.

        Registered as the keep-alive worker's per-iteration tick, and
        only when ``self_check_interval`` is set, so it runs on the
        worker thread between subscription reads: the natural cadence
        for a periodic holder-side check, and the one place that needs
        no third thread. While the lock is anything but
        `_LockState.HELD` this is a no-op - an idle, acquiring or lost
        lock has no held subscription whose delivery could be
        verified - and while held, a check runs once the gate armed by
        `_confirm_held` expires, re-arming it after every passed check.

        A failed check raises out of this method into the worker's
        read loop, which routes it through `_on_worker_exception`
        exactly like a socket error: `RedisLockSelfCheckError` is a
        ``redis.exceptions.ConnectionError``, so the loss is
        classified as a connection loss and every loss channel behaves
        identically to a socket-detected revocation.

        Both reads of the gate run under `_state_lock`, the same lock
        `_confirm_held` arms it under. `_mode_lock` is never taken
        here, so the no-path-holds-both-locks invariant between the
        two locks stands.

        Args:
            held_pubsub: The held subscription the worker is reading.
                Passed through to `_run_self_check`, which keeps
                servicing it so pings - the check's own included - are
                still answered while the check waits for its reply.
        """
        # The tick is only registered when the interval is set, so the
        # cast states an invariant rather than an assumption.
        interval: float = typing.cast('float', self.self_check_interval)
        with self._state_lock:
            if self._lock_state is not _LockState.HELD:
                return
            if time.monotonic() < self._next_self_check:
                return
        try:
            self._run_self_check(held_pubsub)
        except _SelfCheckAbandoned:
            # The lock was released mid-check. There is nothing left
            # to verify and nothing to escalate.
            return
        with self._state_lock:
            self._next_self_check = time.monotonic() + interval

    def _run_self_check(self, held_pubsub: redis.client.PubSub) -> None:
        """Verify the held subscription end to end, or raise.

        Publishes an ordinary liveness ping to the lock's own channel -
        the same wire shape `_collect_lock_holders` sends, carrying a
        private single-use response channel - and requires this
        holder's *own* reply to arrive through that response channel in
        time. The reply can only arrive when the whole loop works: the
        publish reached the server, the server delivered the ping to
        the held subscription, `channel_handler` answered it, and the
        answer travelled back through a fresh subscription. That is
        what closes the half-open-link hole socket-level detection
        leaves open: a subscription whose socket is open but silently
        delivers nothing fails this check within one interval instead
        of surviving until the kernel gives up on retransmits.

        The reply deadline is ``min(self_check_interval,
        unavailable_timeout)``: `unavailable_timeout` is already the
        protocol's bound on how long a healthy holder may take to
        answer a ping - any contended prober reaps this holder after
        that long - and capping at the interval keeps at most one
        check in flight per interval. The deadline covers the response
        channel's subscribe confirmation too, so a command path that
        cannot even set up the return channel fails the check as well.
        Deliberate, because such a holder cannot answer other probers
        either, though it does mean a command-connection outage can
        cost a hold whose subscription was actually fine.

        The check never disturbs the channel: it reads no subscriber
        count, reaps nobody, and leaves the held subscription alone
        apart from servicing it. Other holders answer the ping like
        any probe ping and their replies are ignored.

        Args:
            held_pubsub: The held subscription to keep servicing while
                the check waits.

        Raises:
            RedisLockSelfCheckError: The subscribe confirmation or this
                holder's own reply did not arrive within the deadline.
            _SelfCheckAbandoned: The lock stopped being held mid-check
                (propagated from `_await_self_check_frame`).
        """
        budget: float = min(
            typing.cast('float', self.self_check_interval),
            self.unavailable_timeout,
        )
        if self._await_own_echo(
            self.get_connection(),
            budget,
            held_pubsub,
            _LockState.HELD,
        ):
            return
        raise RedisLockSelfCheckError(
            f'Redis lock {self.holder_id} did not receive its own '
            f'self-check reply on channel {self.channel!r} within '
            f'{budget} seconds'
        )

    def _await_own_echo(
        self,
        connection: redis.client.Redis,
        budget: float,
        held_pubsub: redis.client.PubSub | None,
        expected_state: _LockState,
    ) -> bool:
        """Ping the channel and wait for this holder's own echo.

        The shared loop of the self-check and the fenced-grant confirm:
        subscribe a private response channel, confirm it, publish a
        ping carrying a fresh nonce, and wait for a reply carrying this
        lock's `holder_id` *after that nonce was read through the held
        subscription*. The reply frame itself proves nothing, since any
        client can publish one carrying this lock's public `holder_id`.
        The proof is the nonce `_on_channel_message` recorded locally
        when the ping reached the held subscription, which no other
        client can set (see `_is_own_probe_reply`). The reply does not
        have to repeat the nonce, so the reply of a subclass that
        replaced `channel_handler` counts like the built-in one.

        In a self-check this thread reads the ping from the held
        subscription itself and the reply is published from that read.
        In a fenced-grant confirm the worker reads the ping, records
        the nonce and hands the message over, and this thread
        publishes the reply through `_answer_handed_ping`. The echo of
        a confirm therefore shows that the held subscription delivered
        the ping, which is the claim of the confirm, and no longer that
        the worker thread could publish on the pool of the caller.

        Args:
            connection: The command connection to publish on and to
                build the response subscription from.
            budget: Seconds the whole exchange may take, confirmation
                included.
            held_pubsub: The held subscription to service every
                polling interval when this runs on the worker thread
                (the self-check), or `None` when the worker's own read
                loop is servicing it (the fenced-grant confirm on the
                acquiring thread).
            expected_state: The lifecycle state the lock must stay in
                for the wait to make sense.

        Returns:
            True when the echo arrived in time, False when the budget
            ran out first.

        Raises:
            _SelfCheckAbandoned: The lock left ``expected_state``.
        """
        deadline: float = time.monotonic() + budget
        poll: float = min(self.thread_sleep_time, budget / 10)
        nonce: str = uuid.uuid4().hex
        # Without a held subscription to service, another thread reads
        # the ping and this one answers it (see `_on_channel_message`).
        # A self-check reads its own ping and needs no hand-over.
        handover: queue.SimpleQueue[dict[str, str]] | None = (
            queue.SimpleQueue() if held_pubsub is None else None
        )
        with self._state_lock:
            self._expected_ping_nonce = nonce
            self._seen_ping_nonce = None
            self._ping_handover = handover
        response_channel: str = f'{self.channel}-{uuid.uuid4().hex}'
        response_pubsub: redis.client.PubSub = self._get_pubsub(
            self._get_response_client(connection),
        )
        try:
            response_pubsub.subscribe(response_channel)
            if not self._await_self_check_frame(
                response_pubsub,
                held_pubsub,
                deadline,
                poll,
                # The confirmation proves the server registered the
                # response subscription, so the reply to the ping
                # published next cannot be dropped for want of a
                # listener (the same discipline as
                # `_collect_lock_holders`).
                lambda frame: frame.get('type') == 'subscribe',
                expected_state,
            ):
                return False
            connection.publish(
                self.channel,
                json.dumps(
                    {
                        'message': 'ping',
                        'response_channel': response_channel,
                        'nonce': nonce,
                    }
                ),
            )
            if handover is not None and not self._answer_handed_ping(
                handover,
                deadline,
                poll,
                expected_state,
            ):
                return False
            return self._await_self_check_frame(
                response_pubsub,
                held_pubsub,
                deadline,
                poll,
                lambda frame: self._is_own_probe_reply(frame, nonce),
                expected_state,
            )
        finally:
            with self._state_lock:
                self._expected_ping_nonce = None
                self._ping_handover = None
            response_pubsub.close()

    def _answer_handed_ping(
        self,
        handover: queue.SimpleQueue[dict[str, str]],
        deadline: float,
        poll: float,
        expected_state: _LockState,
    ) -> bool:
        """Run `channel_handler` for the ping the reader handed over.

        The second half of the hand-over `_on_channel_message` starts,
        on the thread that published the ping and waits for its echo.
        It runs after that PUBLISH has returned, so the PUBLISH of the
        ping and the PUBLISH of its answer use the pool of the caller
        one after the other, and the connection of the answer is back
        in that pool before the echo can be read.

        The message can only come out of the hand-over, which only the
        reader of the held subscription fills. This thread knows what
        it published, and it still answers nothing the subscription did
        not deliver.

        The wait blocks on the hand-over itself, so it ends when the
        reader leaves the ping there and not at the next polling
        interval. The lifecycle state is read after every wait and
        before the hook runs: a ping handed over to an attempt that has
        ended is not answered, because nobody waits for that answer.

        An `Exception` out of the hook goes where it went while the
        worker ran the hook, to `_on_worker_exception`, which records
        it, logs the failed attempt and stops the worker. That holds
        while the lock has the worker it had when the hook was called.
        The worker is compared under `_state_lock`, and the handler is
        called after that lock is let go, as the worker called it. A
        handler of a subclass may release the lock, a release joins the
        worker, and the worker takes `_state_lock` on its own, for a
        round of the self-check and for a ping that carries a nonce.

        A lock that has that worker at the comparison is in this
        attempt, or a release on another thread has set it idle and has
        not taken the worker off yet, or a second thread got past the
        guard of `acquire` before this attempt subscribed and runs on
        the same worker. That second thread can hold the lock by now,
        and the handler then takes the error of this hook for the loss
        of its hold. The handler takes `_state_lock` itself where it
        reads the state, and one window stays open between the
        comparison and that read, as wide as whatever a handler of a
        subclass does before it calls this one. For the handler to take
        the error of this hook for the loss of a hold, another thread
        would have to finish in that window a `release`, which joins the
        worker and sleeps 10 ms after it, and a whole new `acquire` up
        to its grant. With a `release` and a new `acquire` that has not
        been granted yet, the handler records the error in that attempt,
        which can then refuse its grant as one whose worker died.
        Neither is ruled out.

        When another thread released the lock while the hook ran and
        the worker is off the lock at the comparison, or that thread
        acquired the lock again, the attempt of the error is over and
        the handler is not called. What it recorded, the next attempt
        would find, and a hold it found, it would report as lost. The
        error is logged as a warning with its traceback and touches
        nothing, and the attempt ends as abandoned.

        Anything that is no `Exception` (`KeyboardInterrupt`,
        `SystemExit`) is no failure of the hook on this thread: it is
        how the thread that called `acquire` is interrupted, and it
        leaves this method like an interrupt anywhere else in the
        confirm.

        The deadline is the one of the confirm, which starts before the
        ping is published, so both PUBLISH round trips of this thread
        run inside it: the one of the ping and the one of the reply the
        hook publishes. The echo is read only after the reply PUBLISH
        has returned. A reply PUBLISH whose own answer comes back after
        the deadline therefore fails the attempt, although the server
        delivered the echo when it took that PUBLISH. With the same
        delay on every connection the echo and that answer arrive
        together, and the confirm takes as long as it did while the
        worker published the reply. `unavailable_timeout` interrupts
        neither PUBLISH in flight. The socket timeout of the caller's
        client does.

        Args:
            handover: The hand-over of the confirm in flight.
            deadline: Monotonic instant at which the confirm gives up.
            poll: Seconds one wait on the hand-over may block.
            expected_state: The state the lock must remain in.

        Returns:
            True when the hook ran and returned. False when the
            deadline passed without a ping, or the hook raised.

        Raises:
            _SelfCheckAbandoned: The lock left ``expected_state``,
                before the hook ran or while it did.
        """
        while time.monotonic() < deadline:
            message: dict[str, str] | None = None
            with contextlib.suppress(queue.Empty):
                message = handover.get(timeout=poll)
            with self._state_lock:
                if self._lock_state is not expected_state:
                    raise _SelfCheckAbandoned
                # Read with the state, so this is the worker of the
                # attempt the hook below runs for. The lock has another
                # worker, or none, once that attempt is over.
                worker: PubSubWorkerThread | None = self.thread
            if message is None:
                continue
            try:
                self.channel_handler(message)
            except Exception as error:  # noqa: BLE001
                own_worker: PubSubWorkerThread | None = None
                with self._state_lock:
                    if worker is not None and self.thread is worker:
                        own_worker = worker
                if own_worker is None:
                    # The attempt of this error is over, or it had no
                    # worker, which no path of the lock leaves behind.
                    # Whatever the handler recorded or stopped now
                    # would belong to another attempt. The error is
                    # not dropped.
                    logger.warning(
                        'Redis lock %s hook failed for the ping of a '
                        'confirm on channel %r whose attempt has ended '
                        'or has no worker thread, so nothing is '
                        'recorded or stopped',
                        self.holder_id,
                        self.channel,
                        exc_info=error,
                    )
                else:
                    # Called as the worker called it, with no lock
                    # held. A handler of a subclass may release the
                    # lock, and a release joins the worker, which takes
                    # `_state_lock` on its own.
                    self._on_worker_exception(
                        error,
                        typing.cast('redis.client.PubSub', own_worker.pubsub),
                        own_worker,
                    )
                with self._state_lock:
                    # An attempt that ended while the hook ran ends as
                    # abandoned, like one that ended while it waited.
                    if self._lock_state is not expected_state:
                        raise _SelfCheckAbandoned from None
                return False
            return True
        return False

    def _await_self_check_frame(
        self,
        response_pubsub: redis.client.PubSub,
        held_pubsub: redis.client.PubSub | None,
        deadline: float,
        poll: float,
        predicate: typing.Callable[[dict[str, typing.Any]], bool],
        expected_state: _LockState = _LockState.HELD,
    ) -> bool:
        """Wait for a response-channel frame matching ``predicate``.

        Each polling interval drains every buffered response frame and
        then, when ``held_pubsub`` is given, services the held
        subscription with one non-blocking read. The servicing is what
        makes the self-check sound rather than self-defeating: it runs
        on the worker thread, whose ordinary read loop is paused for
        the duration, and the check's own ping arrives through exactly
        that held subscription - without the read here,
        `channel_handler` would never see the ping and every check
        would time out. Other probers' pings keep being answered
        through the same read. The fenced-grant confirm runs on the
        acquiring thread while the worker's read loop is live and
        passes `None`.

        Args:
            response_pubsub: The check's own response subscription.
            held_pubsub: The held subscription to service every
                interval, or `None` when another thread services it.
            deadline: Monotonic instant at which the wait gives up.
            poll: Seconds each response read may block, pacing the
                loop.
            predicate: Decides whether a frame is the one awaited.
            expected_state: The state the lock must remain in.

        Returns:
            True when a matching frame arrived, False when the
            deadline passed first.

        Raises:
            _SelfCheckAbandoned: The lock left ``expected_state``, which
                a concurrent `release` does before it stops the worker.
                The wait is moot then and must declare neither success
                nor loss.
        """
        while time.monotonic() < deadline:
            with self._state_lock:
                if self._lock_state is not expected_state:
                    raise _SelfCheckAbandoned
            frame: dict[str, typing.Any] | None = _read_frame(
                response_pubsub,
                poll,
            )
            while frame is not None:
                if predicate(frame):
                    return True
                frame = _read_frame(response_pubsub, 0)
            if held_pubsub is not None:
                for _ in range(_HELD_SERVICE_FRAMES):
                    if (
                        _read_frame(
                            held_pubsub,
                            0,
                            ignore_subscribe_messages=True,
                        )
                        is None
                    ):
                        break
        return False

    def _is_own_probe_reply(
        self,
        frame: dict[str, typing.Any],
        nonce: str,
    ) -> bool:
        """Report whether ``frame`` is this holder's echo of ``nonce``.

        A self-check ping is an ordinary probe ping, so every holder
        on the channel answers it, and only this lock's own echo
        proves the delivery path. The frame alone cannot prove that:
        `holder_id` is public (it is in the connection name and in
        every reply), so any client can publish a record carrying it.
        What no other client can do is make `_on_channel_message`
        record the ping's nonce in `_seen_ping_nonce`, which only
        happens when the ping arrived through the held subscription.
        Both are required: a frame carrying this holder's id, and the
        local record of exactly this nonce. The frame is not searched
        for the nonce, because the record a subclass publishes from its
        own `channel_handler` has the 4.4.2 shape and carries none.
        Foreign replies parse to their own ids, and a frame that does
        not parse as a protocol record parses to a synthetic
        ``legacy-<n>`` id, which can never equal a uuid4 hex
        `holder_id`.

        Args:
            frame: A pubsub frame from the response channel.
            nonce: The nonce the ping in flight carried.

        Returns:
            True when the frame is this holder's reply to that ping.
        """
        holder: RedisLockHolder = self._parse_lock_response(
            frame.get('data'),
            0,
        )
        if holder.holder_id != self.holder_id:
            return False
        with self._state_lock:
            return self._seen_ping_nonce == nonce

    def _confirm_held(self) -> bool:
        """Promote a won acquisition to `_LockState.HELD`, or refuse.

        The confirm handshake that closes the flag-transition race: the
        subscription connection can die in the microseconds between the
        probe result that decided the acquisition and the state update
        that records it. Both `acquire` success sites call this under
        `_state_lock`, the same lock `_on_worker_exception` takes, so
        exactly two interleavings exist. Handler first: the error is
        recorded while the state is still `_LockState.ACQUIRING`, the
        handler takes its quiet attempt-scoped path, and this method
        sees the error and refuses. Confirm first: the state is
        `_LockState.HELD` by the time the handler runs, so the loud
        LOST path fires. In neither ordering does `acquire` return
        success with a dead worker and no notification.

        The liveness check additionally covers a worker that died
        without the handler running at all, which redis-py permits when
        ``pubsub.close()`` raises after a clean stop.

        Returns:
            True when the lock is now held. False when the attempt must
            be treated as failed because the worker already died or
            recorded an error.
        """
        thread: PubSubWorkerThread | None = self.thread
        with self._state_lock:
            if self._lost_error is not None:
                return False
            if thread is None or not thread.is_alive():
                return False
            self._lock_state = _LockState.HELD
            if self.self_check_interval is not None:
                # Arm the self-check gate: the first check runs one
                # full interval into the hold, not at the instant of
                # the grant the confirm probe just verified.
                self._next_self_check = (
                    time.monotonic() + self.self_check_interval
                )
            return True

    def _waiting_attempt_failed(self) -> bool:
        """Report whether the current attempt's worker is already dead.

        Checked by `acquire` before reusing an existing subscription for
        the next attempt. A recorded error or a worker thread that is no
        longer alive both mean the subscription backing this attempt is
        gone: Redis dropped the subscriber with the connection, so
        continuing to probe on top of it would wait on a lock this
        process is no longer counted for.

        Returns:
            True when the attempt must be abandoned and the next one
            should subscribe from scratch.
        """
        with self._state_lock:
            if self._lost_error is not None:
                return True
        thread: PubSubWorkerThread | None = self.thread
        return thread is None or not thread.is_alive()

    def _abandon_failed_attempt(self) -> None:
        """Consume a failed attempt so the next one starts from scratch.

        Clears the recorded worker error, resets the lifecycle to
        `_LockState.ACQUIRING`, rolls an exclusive lock's mode back to
        `RedisLockMode.PENDING` (forgetting any election, which a lock
        without a live subscription may not advertise), and tears the
        dead subscription down. The teardown is best effort: it usually
        runs against the same dead connection that killed the attempt,
        so a teardown failure is logged rather than allowed to abort
        the retry loop that exists to survive exactly these failures.

        Also used by `acquire` to reset an instance whose previous hold
        ended in `_LockState.LOST`, which is what makes lost instances
        reusable.
        """
        with self._state_lock:
            self._lost_error = None
            self._lock_state = _LockState.ACQUIRING
            # A token drawn for a grant whose confirm was then refused
            # belongs to no hold. The INCR it burned is a harmless gap
            # in the counter.
            self._fence_token = None
        if self.flags == constants.LockFlags.EXCLUSIVE:
            with self._mode_lock:
                self.mode = RedisLockMode.PENDING
                self.writer_elected = False
        try:
            self._unsubscribe()
        except Exception:
            logger.warning(
                'Redis lock %s failed to tear down a dead subscription '
                'attempt',
                self.holder_id,
                exc_info=True,
            )

    @property
    def lost(self) -> bool:
        """Whether a held lock was revoked and the loss is unhandled.

        True from the moment the keep-alive worker observed the
        revocation until the next `acquire` resets the instance.
        Deliberately still True after `release`, so code using bare
        ``acquire()``/``release()`` can check it afterwards; the raising
        counterpart is `ensure_held`.

        Returns:
            True when the lock is in the lost state.
        """
        with self._state_lock:
            return self._lock_state is _LockState.LOST

    def ensure_held(self) -> None:
        """Raise if the lock was lost, return quietly otherwise.

        The check to sprinkle through a long critical section: cheap
        (one mutex acquisition, no network traffic), and the only way a
        loss interrupts a running body deterministically, since the
        optional main-thread interrupt is best effort by nature.

        This reports revocation, not acquisition: it also returns
        quietly on a lock that is idle or still acquiring, so calling
        it only makes sense between a successful `acquire` and the
        matching `release`.

        Raises:
            ~portalocker.exceptions.LockLostError: The lock was revoked
                while held. The error that killed the subscription is
                attached as ``__cause__``.
        """
        if self.lost:
            raise self._lock_lost_error()

    def _lock_lost_error(self) -> exceptions.LockLostError:
        """Build the `LockLostError` describing this lock's loss.

        Returns:
            The error, carrying `channel` and `holder_id`, with the
            exception that killed the keep-alive worker attached as
            ``__cause__`` so tracebacks show the revocation and its
            cause as one chain.
        """
        with self._state_lock:
            cause: BaseException | None = self._lost_error
        error: exceptions.LockLostError = exceptions.LockLostError(
            exceptions.LockException.LOCK_FAILED,
            f'Redis lock {self.holder_id} on channel {self.channel!r} was '
            'revoked while held',
            channel=self.channel,
            holder_id=self.holder_id,
        )
        error.__cause__ = cause
        return error

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: typing.Any,
    ) -> bool | None:
        """Release the lock, raising `LockLostError` for a silent loss.

        A lock that was lost mid-block and whose body nevertheless
        finished cleanly would otherwise end the ``with`` statement
        looking successful, which is exactly the silent divergence a
        revoked lock must not produce. The loss is therefore re-raised
        here - after the release, so the teardown always runs - but only
        when no exception is already propagating out of the body: the
        body's own failure is the more specific signal and must not be
        masked (the loss stays observable through `lost` either way).
        `lost` is read *after* the release: the LOST state is sticky
        through `release`, so reading it afterwards also catches a
        revocation that lands in the instant the block is already
        exiting.

        A release failure follows `Lock.__exit__`'s discipline: with an
        exception already leaving the body it is chained onto that
        exception as its ``__context__`` (with a note attached) instead
        of replacing it, and only with a clean body does the release
        error itself propagate.

        Args:
            exc_type: Type of the exception leaving the block, if any.
            exc_value: The exception instance, if any.
            traceback: The traceback of that exception, if any.

        Returns:
            `None`, so a body exception keeps propagating once the lock
            has been released.

        Raises:
            ~portalocker.exceptions.LockLostError: The lock was revoked
                while the block ran and the block raised nothing itself.
            Exception: Whatever `release` raises, but only when the
                block itself ended without an exception.
        """
        try:
            self.release()
        except Exception as release_error:
            if exc_value is None:
                # Nothing to mask, the release error is the only
                # failure. A loss stays observable through `lost`.
                raise
            utils._chain_release_error(  # pyright: ignore[reportPrivateUsage]
                exc_value,
                release_error,
            )
            return None
        if exc_type is None and self.lost:
            raise self._lock_lost_error()
        return None

    def _parse_lock_response(
        self,
        raw_data: typing.Any,
        legacy_index: int,
    ) -> RedisLockHolder:
        """Turn one raw ping reply into a `RedisLockHolder`.

        A reply is accepted as a protocol record only if it decodes to a
        mapping whose ``protocol`` equals `REDIS_LOCK_PROTOCOL_VERSION`
        and whose ``holder_id`` and ``mode`` are both strings, with
        ``mode`` naming a known `RedisLockMode`. Everything else - a bare
        timestamp from portalocker 3.2.0, a truncated payload, a mode
        some future version invents - falls back to a synthetic legacy
        holder.

        That fallback is deliberately pessimistic. It reports
        `RedisLockMode.EXCLUSIVE`, so anything unrecognised blocks
        readers and writers alike. Assuming `RedisLockMode.SHARED` for a
        participant whose intentions could not be read would hand out
        overlapping locks, which is the one outcome a lock may never
        produce.

        Legacy replies carry no identity, so they cannot be de-duplicated
        by holder id the way protocol replies are. `legacy_index` gives
        each one a distinct ``legacy-<n>`` id, so two silent old holders
        count as two holders instead of collapsing into one and leaving
        the caller short of the subscriber count it expected.

        The optional ``elected`` key is read as a strict boolean.
        Anything else, including its absence, parses as `None`, which
        `RedisLockHolder.elected` documents as "the holder predates the
        field". Records from portalocker 4.0 and 4.1 lack the key, so
        they land on `None` here without falling back to a legacy
        holder: the record itself is still a perfectly valid protocol
        version 1 record.

        Args:
            raw_data: The message payload exactly as received, normally a
                JSON string but not required to be anything in
                particular.
            legacy_index: How many legacy replies this probe has already
                seen. Used only to build a unique fallback holder id.

        Returns:
            The parsed holder, or a legacy exclusive holder when the
            reply could not be interpreted.
        """
        data: dict[str, typing.Any] | None = _decode_frame(
            raw_data,
            self._max_frame_chars(),
        )
        if data is not None:
            holder_id: typing.Any = data.get('holder_id')
            mode: typing.Any = data.get('mode')
            protocol: typing.Any = data.get('protocol')
            if (
                protocol == REDIS_LOCK_PROTOCOL_VERSION
                and isinstance(holder_id, str)
                and isinstance(mode, str)
                and mode in RedisLockMode._value2member_map_
            ):
                elected_value: typing.Any = data.get('elected')
                elected: bool | None = (
                    elected_value if isinstance(elected_value, bool) else None
                )
                return RedisLockHolder(
                    holder_id=holder_id,
                    mode=RedisLockMode(mode),
                    elected=elected,
                )

        return RedisLockHolder(
            holder_id=f'legacy-{legacy_index}',
            mode=RedisLockMode.EXCLUSIVE,
            legacy=True,
        )

    def _kill_unavailable_locks(
        self,
        connection: redis.client.Redis,
        responding_holders: typing.Iterable[RedisLockHolder],
    ) -> int:
        """Kill the connections of holders that did not answer the ping.

        Called only when a probe collected fewer replies than there are
        subscribers on the channel. A subscriber Redis still counts but
        that no longer answers is a crashed or wedged process; because
        ownership lives in the connection, killing that connection is
        precisely what releases its lock, and the next probe then sees a
        consistent channel again.

        Every entry in ``CLIENT LIST`` is matched against the two naming
        schemes this package has used:

        - exactly `legacy_client_name`: a portalocker 3.2.0 or older
          holder. Killed unless some legacy reply arrived in this probe,
          since old holders are indistinguishable from one another.
        - `legacy_client_name` plus a `holder_id` suffix. The suffix must
          be exactly 32 lowercase hex characters, the shape of the uuid4
          hex `holder_id` every lock allocates, and the holder is killed
          unless that exact id replied.

        The suffix shape is validated because channel names may
        themselves contain ``-lock-``. A holder of channel ``a-lock-b``
        is named ``a-lock-b-lock-<id>``, which starts with channel
        ``a``'s prefix but does not parse as one of its holders. A bare
        prefix match here used to kill those healthy neighbours, along
        with any unrelated client that coincidentally shared the prefix
        (#142).

        This lock names its own connection the same way, so the caller
        must include its own reply in `responding_holders` or it will
        kill itself. It does: a probing lock is subscribed to its own
        channel and answers its own ping.

        Args:
            connection: The connection to run ``CLIENT LIST`` and
                ``CLIENT KILL`` on.
            responding_holders: The holders that did answer this probe.
                Anything named like a holder of this channel but absent
                from this list is considered crashed.

        Returns:
            How many connections were killed. Zero means the silent
            subscriber is not named like a holder at all, which the
            caller reports (see `_warn_foreign_subscribers`).
        """
        killed: int = 0
        holders: list[RedisLockHolder] = list(responding_holders)
        responding_holder_ids: set[str] = {
            holder.holder_id for holder in holders if not holder.legacy
        }
        legacy_responded: bool = any(holder.legacy for holder in holders)
        # fakeredis rejects `client_list('pubsub')`, so the list stays
        # unfiltered and the name shape does all the narrowing.
        holder_name_pattern: re.Pattern[str] = re.compile(
            re.escape(self.legacy_client_name) + '-(?P<holder_id>[0-9a-f]{32})'
        )
        clients: list[dict[str, str]] = connection.client_list()
        for client_ in clients:
            client_name: str = client_.get('name', '')
            match: re.Match[str] | None = holder_name_pattern.fullmatch(
                client_name,
            )
            unavailable: bool = (
                client_name == self.legacy_client_name and not legacy_responded
            ) or (
                match is not None
                and match.group('holder_id') not in responding_holder_ids
            )
            if unavailable:
                logger.warning(
                    'Killing unavailable redis client: %r',
                    client_,
                )
                connection.client_kill_filter(client_.get('id'))
                killed += 1
        return killed

    def _warn_foreign_subscribers(self, unidentified: int) -> None:
        """Report, once per acquire, subscribers nobody can account for.

        A probe that stays short of ``PUBSUB NUMSUB`` while the reaper
        finds nothing named like a holder means something outside the
        protocol is subscribed to the lock channel: a plain SUBSCRIBE
        from any client of the server is enough, and it blocks every
        exclusive acquire for as long as it lives, because the count can
        never be matched and no connection can be attributed to it. The
        lock cannot fix that - the fix is a channel reserved for
        portalocker clients, enforced with Redis ACL channel permissions
        - but it can say so instead of retrying in silence until the
        timeout ends in a bare ``AlreadyLocked``.

        Args:
            unidentified: How many counted subscribers neither answered
                nor matched a holder name.
        """
        with self._state_lock:
            if self._foreign_subscribers_warned:
                return
            self._foreign_subscribers_warned = True
        logger.warning(
            'Redis lock %s on channel %r is blocked by %d unidentified '
            'subscriber(s) that neither answer pings nor carry a holder '
            'name; reserve the channel for portalocker clients (Redis '
            'ACL channel permissions) or the lock stays unavailable',
            self.holder_id,
            self.channel,
            unidentified,
        )

    def _drain_probe_replies(
        self,
        pubsub: redis.client.PubSub,
        holders: dict[str, RedisLockHolder],
        expected_subscribers: int,
        check_interval: float,
    ) -> bool:
        """Read every buffered reply within one polling interval.

        Reading a single message per interval would cap the throughput
        at one reply per interval, and a channel with more holders than
        intervals could then never be probed conclusively, so every
        probe would kill healthy holders (#138). The first read waits up
        to `check_interval` for a reply, the follow-up reads first empty
        the local buffer at ``timeout=0`` and then, when that comes up
        empty, poll once with the short `_PROBE_REPLY_GRACE` timeout.
        Holders answer one after another, so the next reply is usually a
        few milliseconds behind the previous one: without the grace poll
        the ``timeout=0`` read missed it almost every time and the probe
        slept a full jittered drain interval per reply, which is what
        stretched every reply-staleness window in this protocol to
        around a hundred milliseconds (#145). Once `expected_subscribers`
        holders have replied, the drain only empties the buffer and
        waits no more.

        Args:
            pubsub: The probe's own subscription to read replies from.
            holders: The replies collected so far, keyed by holder id
                and extended in place. The number of legacy entries in
                it doubles as the index for the next synthetic
                ``legacy-<n>`` id.
            expected_subscribers: Reply count after which the drain
                only empties the buffer and waits no more.
            check_interval: Seconds the first read may wait for a reply.
                Also caps the grace poll, so a zero interval keeps the
                drain strictly non-blocking after the first read.

        Returns:
            False when the replies cannot be trusted and the probe must
            be reported inconclusive, True otherwise. Every reply is
            published on a response channel any client of the server
            can write to, so the reply set is checked for the two
            shapes a forger produces and an honest channel never does:
            two different records for one holder id (including a record
            claiming this lock's own id that does not match its own
            state), and more distinct protocol ids than ``PUBSUB
            NUMSUB`` counted. Because of the latter, draining does not
            stop the moment the count is reached: the buffer is emptied,
            so a surplus reply that has already arrived is seen. No
            grace poll is spent after the count, so a surplus reply that
            is still in flight is not waited for, as on 4.4.2.
        """
        grace: float = min(_PROBE_REPLY_GRACE, check_interval)
        trusted: bool = True
        frames: int = 0
        message: dict[str, typing.Any] | None = _read_frame(
            pubsub,
            check_interval,
        )
        while message is not None:
            frames += 1
            if frames > expected_subscribers + _SURPLUS_DRAIN_FRAMES:
                # A flood (duplicates, noise) must not pin this pass,
                # and it must not be decided from either: whatever a
                # flood is hiding behind the cap was never read.
                trusted = False
                break
            if message.get('type') == 'message' and not (
                self._record_probe_reply(
                    holders, message, expected_subscribers
                )
            ):
                trusted = False
            message = _next_probe_frame(
                pubsub,
                grace,
                len(holders) < expected_subscribers,
            )
        return trusted

    def _record_probe_reply(
        self,
        holders: dict[str, RedisLockHolder],
        message: dict[str, typing.Any],
        expected_subscribers: int,
    ) -> bool:
        """Record one reply of a probe in `holders`.

        Args:
            holders: The replies so far by holder id, updated in place.
            message: A ``message`` frame from the response channel.
            expected_subscribers: The subscriber count of the probe.

        Returns:
            False when the reply contradicts an earlier one or brings
            more distinct holders than there are subscribers, so the
            probe cannot be trusted. True otherwise.
        """
        legacy_index: int = sum(holder.legacy for holder in holders.values())
        holder_record: RedisLockHolder = self._parse_lock_response(
            message.get('data'),
            legacy_index,
        )
        consistent: bool = self._reply_is_consistent(holders, holder_record)
        holders[holder_record.holder_id] = holder_record
        distinct: int = sum(not holder.legacy for holder in holders.values())
        return consistent and distinct <= expected_subscribers

    def _reply_is_consistent(
        self,
        holders: dict[str, RedisLockHolder],
        record: RedisLockHolder,
    ) -> bool:
        """Report whether ``record`` agrees with what this probe knows.

        A record for this lock's own id must match this lock's own
        current mode and election, which only this lock's handler can
        report. A second record for any other id must repeat the first
        one exactly: a holder answers one ping once, and a retransmit
        carries the same content, while a different mode or election
        for the same id is either a forgery or a holder that changed
        state mid-probe, and neither is a basis for a decision.

        Args:
            holders: The records collected so far, by holder id.
            record: The record just parsed.

        Returns:
            True when the record is consistent, False otherwise.
        """
        if record.legacy:
            return True
        if record.holder_id == self.holder_id:
            with self._mode_lock:
                own_mode: RedisLockMode = self.mode
                own_elected: bool = self.writer_elected
            return record.mode is own_mode and record.elected == own_elected
        previous: RedisLockHolder | None = holders.get(record.holder_id)
        return previous is None or previous == record

    def _collect_lock_holders(
        self,
        connection: redis.client.Redis,
        expected_subscribers: int,
        timeout: float,
        reap: bool = True,
    ) -> list[RedisLockHolder] | None:
        """Probe the channel and report who is holding the lock.

        Publishes a ping on the lock channel carrying a private,
        single-use response channel (``<channel>-<uuid4>``) and gathers
        the answers. That channel is subscribed *and its subscription
        confirmed* before the ping goes out, so a fast holder cannot
        reply into a subscription that is not listening yet; the
        confirmation frame is drained here rather than counted as a
        reply. That wait is bounded by ``timeout``: if no confirmation
        arrives in time the ping is published anyway, and replies that
        beat the subscription are missed, which shows up as an
        inconclusive probe. The probe uses its own short-lived pubsub,
        which is always closed again, so the subscription that holds the
        lock is never disturbed.

        Answers are keyed by holder id, so a holder that answers twice is
        counted once, and collection stops as soon as
        `expected_subscribers` distinct holders have replied. Every
        polling interval drains all the replies that are already buffered
        instead of reading a single one, so the interval paces the
        polling rather than capping the reply throughput. A channel with
        more holders than the timeout has intervals can therefore still
        be probed conclusively.

        Returning `None` is not the same as returning an empty list, and
        the difference is the reason `_resolve_lock_holders` guards every
        branch on ``holders is not None``:

        - `None` means *could not determine*. The probe is unusable and
          the only safe response is to try again. Reading it as "nobody
          holds the lock" would hand out a lock that somebody else may
          well be holding.
        - A list is a positive statement about who is there, and can be
          acted on. It always contains this lock itself, because a
          probing lock is subscribed to its own channel and answers its
          own ping. An empty list would mean nobody at all is there, but
          `acquire` never asks in that situation: it short-circuits when
          it is the only subscriber.

        A probe is inconclusive in three ways:

        1. The subscriber count no longer matched ``expected_subscribers``
           immediately before the ping went out. The expectation was
           already stale, so the probe is abandoned before it puts any
           traffic on the channel.
        2. The count changed while the replies were being collected,
           checked each polling interval while replies are still
           outstanding and once more after collection. Someone joined
           or left, so the replies describe a channel that no longer
           exists in that shape, and a decision made from them could be
           wrong for either party. The interval check also stops an
           incomplete collection from waiting out the full timeout for
           a reply whose sender already left the channel.
        3. Fewer distinct holder ids replied than there were subscribers.
           Somebody counted by Redis is not answering, which normally
           means it crashed, though a holder too slow to answer inside
           ``timeout`` is treated the same way.
           `_kill_unavailable_locks` reaps those connections and the
           probe still reports inconclusive so that the caller retries
           against the cleaned-up channel.

        The two count checks bracket the collection window, but ``PUBSUB
        NUMSUB`` reports how many subscribers there are, not who they
        are, so count-preserving churn between the two checks - one
        holder leaving while another joins - remains undetectable and
        such a probe passes as conclusive. Losing waiters produce exactly
        that churn routinely, since they unsubscribe between attempts. A
        single probe can therefore still be built on a stale sample, and
        what contains the damage is what happens after. A writer that
        promoted
        on such a sample is visible as `RedisLockMode.EXCLUSIVE` to every
        later probe, so retrying losers back off, and its own promotion
        does not stand on this one probe either: the confirm probe in
        `_confirm_exclusive_promotion` re-checks the channel while the
        promotion is already on the wire and demotes when a churn-hidden
        holder surfaces (#145). Only a rival hidden from *that* probe as
        well - a second count-preserving join landing in the instant
        between its count pre-check and its ping - stays unseen, on both
        sides at once for an actual double.

        Args:
            connection: The connection to publish the ping on and to run
                the subscriber count against.
            expected_subscribers: How many subscribers the caller counted
                just before probing. This is both the target number of
                replies and the value the count is re-checked against.
            timeout: Seconds to spend waiting for the subscribe
                confirmation and, separately, for the replies. Polling
                uses `thread_sleep_time` or a tenth of this timeout,
                whichever is smaller.
            reap: Whether inconclusive case 3 above may kill the silent
                subscribers. `acquire` reaps; the read-only `probe`
                passes False so observing a channel can never modify
                it.

        Returns:
            The holders that answered, or `None` when the probe was
            inconclusive.
        """
        self._probe_saw_departure = False
        response_channel: str = f'{self.channel}-{uuid.uuid4().hex}'
        check_interval: float = min(self.thread_sleep_time, timeout / 10)
        pubsub: redis.client.PubSub = self._get_pubsub(
            self._get_response_client(connection),
        )
        holders: dict[str, RedisLockHolder] = {}
        try:
            pubsub.subscribe(response_channel)
            for _ in self._timeout_generator(timeout, check_interval):
                confirmation: dict[str, typing.Any] | None = _read_frame(
                    pubsub,
                    check_interval,
                )
                if confirmation and confirmation.get('type') == 'subscribe':
                    break

            # First half of the count bracket: a probe whose expectation
            # is already stale is abandoned before the ping goes out.
            precheck_subscribers: int = self._get_subscriber_count(
                connection,
            )
            if precheck_subscribers != expected_subscribers:
                return None

            connection.publish(
                self.channel,
                json.dumps(
                    {
                        'message': 'ping',
                        'response_channel': response_channel,
                    }
                ),
            )

            for _ in self._timeout_generator(timeout, check_interval):
                if not self._drain_probe_replies(
                    pubsub,
                    holders,
                    expected_subscribers,
                    check_interval,
                ):
                    # Forged or conflicting replies: nothing in this
                    # reply set can be attributed, so it decides
                    # nothing (and reaps nobody).
                    return None
                if len(holders) >= expected_subscribers:
                    break
                # Somebody joined or left while the replies were coming
                # in: the probe is inconclusive either way (case 2), so
                # stop waiting for replies that may never come instead
                # of burning the whole timeout on them. A waiter that
                # backs off right after answering used to cost exactly
                # that stall (#145). Returning here skips the reap on
                # purpose: a changed count is churn, not a crashed
                # holder, and reaping is only safe when the count held
                # steady while a subscriber stayed silent.
                moved_to: int = self._get_subscriber_count(connection)
                if moved_to != expected_subscribers:
                    self._probe_saw_departure = moved_to < expected_subscribers
                    return None

            return self._conclude_probe(
                connection,
                holders,
                expected_subscribers,
                reap,
            )
        finally:
            pubsub.close()

    def _conclude_probe(
        self,
        connection: redis.client.Redis,
        holders: dict[str, RedisLockHolder],
        expected_subscribers: int,
        reap: bool,
    ) -> list[RedisLockHolder] | None:
        """Turn a finished reply collection into a probe result.

        The second half of the count bracket and the short-probe arm of
        `_collect_lock_holders`: a count that moved is churn (case 2), a
        reply set short of the count is case 3 and, when ``reap`` is
        set, kills the holders that stayed silent. A short probe that
        reaps nothing is reported through `_warn_foreign_subscribers`,
        since nothing on this side can ever make it conclusive.

        Args:
            connection: The connection to recount and reap on.
            holders: The replies collected, by holder id.
            expected_subscribers: The count the probe was built on.
            reap: Whether silent holders may be killed.

        Returns:
            The holders, or `None` when the probe was inconclusive.
        """
        current_subscribers: int = self._get_subscriber_count(connection)
        logger.debug(
            'Redis lock %s probe expected=%d received=%d current=%d',
            self.holder_id,
            expected_subscribers,
            len(holders),
            current_subscribers,
        )
        if current_subscribers != expected_subscribers:
            self._probe_saw_departure = (
                current_subscribers < expected_subscribers
            )
            return None
        if len(holders) < expected_subscribers:
            if reap:
                killed: int = self._kill_unavailable_locks(
                    connection,
                    holders.values(),
                )
                if killed == 0:
                    self._warn_foreign_subscribers(
                        expected_subscribers - len(holders),
                    )
            return None
        return list(holders.values())

    def _holders_are_compatible(
        self,
        holders: list[RedisLockHolder],
    ) -> bool:
        """Report whether this lock may join the holders already present.

        The whole compatibility matrix fits in one expression because
        only one combination is allowed::

            our flags   the holders present       result
            ---------   -------------------       ------
            SHARED      all SHARED                compatible
            SHARED      any PENDING or EXCLUSIVE  not compatible
            EXCLUSIVE   anything at all           not compatible

        An exclusive lock never joins anybody; it goes through the
        election in `_writer_is_elected` instead. A reader joins only a
        set of pure readers, and a single `RedisLockMode.PENDING` holder
        is enough to keep it out - that is the rule that stops an endless
        stream of readers from starving a waiting writer. Legacy holders
        are recorded as `RedisLockMode.EXCLUSIVE`, so an old participant
        blocks readers too.

        This lock's own reply is part of `holders`, and a shared lock
        advertises `RedisLockMode.SHARED` from construction onwards, so
        seeing itself in the list never makes it incompatible with
        itself.

        Args:
            holders: The holders returned by a conclusive probe.

        Returns:
            True when this lock can be added to the existing holders
            without violating exclusivity.
        """
        return self.flags == constants.LockFlags.SHARED and all(
            holder.mode is RedisLockMode.SHARED for holder in holders
        )

    def _writer_is_elected(
        self,
        holders: list[RedisLockHolder],
    ) -> bool:
        """Report whether this lock is the writer elected to go next.

        Returns False at once if any holder is already
        `RedisLockMode.EXCLUSIVE`: the lock is owned, so there is
        nothing to elect. It also returns False when any other holder
        advertises ``elected``: that peer won a previous election and is
        waiting for the readers to drain, so a fresh contender defers to
        it instead of rerunning the sort against it (#143). Otherwise
        the ids of every `RedisLockMode.PENDING` holder are sorted and
        the lowest one wins.

        Sorting is the entire trick, and it is worth spelling out why it
        works. There is no coordinator here, and no lock to take before
        taking the lock. What every contender does have is the result of
        its own probe, and each probe asked the same channel at
        approximately the same time, so they all see the same set of
        pending ids. Sorting that set is a pure function of its contents,
        so every contender independently computes the *same* winner, and
        only the one whose own `holder_id` sorts first concludes that it
        won. No message needs to be exchanged to agree.

        Contenders whose probes disagree - someone joined halfway
        through - do not corrupt the outcome, because a probe taken
        during a membership change is discarded upstream:
        `_collect_lock_holders` returns `None` when the subscriber count
        moved. The losers simply retry, and a loser that keeps losing is
        bounded by the caller's timeout, not by the election.

        Winning here is also not the last word. A reply is a snapshot,
        so a contender can win this sort from a reply that predates a
        peer's own promotion - most easily the uncontended fast path,
        which never probes at all. The promotion that follows a win is
        therefore verified by `_confirm_exclusive_promotion` before
        `acquire` reports success, and a winner whose view turns out
        stale demotes there instead of standing on it (#145).

        The deference rule is what makes an election stick. Winning is
        remembered in `writer_elected` and advertised on every ping
        reply, so later writers see the incumbent and stand down no
        matter how their ids compare. Without it a lower-id newcomer
        would win the rerun sort and usurp a writer that had already
        been waiting (#143). Among fresh contenders the sort stays what
        it always was: holder ids are uuid4 hex strings, so the order is
        arbitrary but stable, a tie-break rather than a priority, and a
        contender that loses it simply retries.

        `RedisLockMode.SHARED` holders do not block the election, so a
        writer can be elected while readers are still draining. Being
        elected is not the same as holding the lock; only
        `_resolve_lock_holders` converts election into ownership, and
        only once no shared holder is left.

        Args:
            holders: The holders returned by a conclusive probe,
                including this lock's own record.

        Returns:
            True when this lock is the pending writer with the lowest
            holder id, nobody holds the lock exclusively, and nobody
            else advertises a won election.

        Example:
            >>> from portalocker import redis
            >>> lock = redis.RedisLock('some_channel')
            >>> lock.holder_id = 'bbb'
            >>> pending = redis.RedisLockMode.PENDING
            >>> lock._writer_is_elected(
            ...     [
            ...         redis.RedisLockHolder('aaa', pending),
            ...         redis.RedisLockHolder('bbb', pending),
            ...     ]
            ... )
            False
            >>> lock._writer_is_elected(
            ...     [
            ...         redis.RedisLockHolder('bbb', pending),
            ...         redis.RedisLockHolder('ccc', pending),
            ...     ]
            ... )
            True

            Even the lowest id defers to an advertised incumbent:

            >>> lock._writer_is_elected(
            ...     [
            ...         redis.RedisLockHolder('bbb', pending),
            ...         redis.RedisLockHolder('zzz', pending, elected=True),
            ...     ]
            ... )
            False
        """
        if any(holder.mode is RedisLockMode.EXCLUSIVE for holder in holders):
            return False
        if any(
            holder.elected and holder.holder_id != self.holder_id
            for holder in holders
        ):
            return False
        pending_holder_ids: list[str] = sorted(
            holder.holder_id
            for holder in holders
            if holder.mode is RedisLockMode.PENDING
        )
        return bool(
            pending_holder_ids and pending_holder_ids[0] == self.holder_id
        )

    def _must_forfeit(
        self,
        holders: list[RedisLockHolder],
    ) -> bool:
        """Report whether an elected writer must give its election up.

        An election is worthless the moment somebody else demonstrably
        outranks it, and this is the complete list of who does. Every
        holder in a conclusive probe, excluding this lock's own record,
        is checked against three rules:

        1. A `RedisLockMode.EXCLUSIVE` holder. Somebody owns the lock,
           and legacy replies are recorded as exclusive too, so this
           rule also covers every peer the incumbent cannot reason
           about. The probe outranks our memory.
        2. A holder advertising ``elected`` with a lower holder id. Two
           incumbents can arise when a ping was answered just before the
           winner's flag became visible, so both sides resolve the
           conflict from the same records: the lower id keeps the
           election, the higher id forfeits. That settles it once both
           flags are visible on the wire. For the round in which a
           stale reply still hides one of them, the hold-off in
           `_resolve_exclusive_writer` keeps either side from
           promoting past the other.
        3. A `RedisLockMode.PENDING` holder whose record lacks the
           ``elected`` field (`RedisLockHolder.elected` is `None`) and
           whose id sorts below ours. That peer runs portalocker 4.0 or
           4.1, will elect itself by the id sort, and cannot be told to
           defer. Forfeiting reproduces the pre-4.2 semantics exactly,
           so a mixed channel is never less safe than 4.1, merely as
           unfair as it always was.

        A 4.2 pending writer with a lower id and ``elected: false``
        matches none of the rules, so the election is kept, but that
        record alone does not make promotion safe: it cannot show
        whether the peer probed before or after this election reached
        the wire, so the peer may be electing itself from a stale view
        right now. `_resolve_exclusive_writer` therefore keeps the
        election without promoting while such a record is present, and
        the next probe round tells a deferring peer (gone from the
        channel) apart from a competing one (visible as elected or
        exclusive, rules 1 and 2 above) (#143).

        Args:
            holders: The holders returned by a conclusive probe,
                including this lock's own record.

        Returns:
            True when the election must be forfeited and this writer
            should retry as a fresh contender.
        """
        for holder in holders:
            if holder.holder_id == self.holder_id:
                continue
            if holder.mode is RedisLockMode.EXCLUSIVE:
                return True
            lower: bool = holder.holder_id < self.holder_id
            if holder.elected and lower:
                return True
            if (
                holder.mode is RedisLockMode.PENDING
                and holder.elected is None
                and lower
            ):
                return True
        return False

    def _resolve_lock_holders(
        self,
        holders: list[RedisLockHolder] | None,
        fail_when_locked: bool,
    ) -> bool:
        """Decide what to do with the result of one probe.

        This is the only place where an observation becomes an action.
        Every branch is guarded on ``holders is not None``, because an
        inconclusive probe must never be read as "the lock is free". The
        election branches themselves live in `_resolve_exclusive_writer`
        and its `None` result routes into the give-up branch here.

        The outcomes, in the order they are tested:

        - **Compatible holders** (see `_holders_are_compatible`): the
          lock is now held. The subscription opened for the probe is
          exactly the subscription that holds it, so nothing more is
          needed.
        - **Already-elected writer, conclusive probe**: the election is
          not rerun against newcomers. Unless `_must_forfeit` says the
          probe outranks it, the incumbent keeps waiting while
          `RedisLockMode.SHARED` holders drain and while any undecided
          lower-id peer is still visible, and promotes `mode` to
          `RedisLockMode.EXCLUSIVE` once the probe is clear of both
          (see `_resolve_exclusive_writer` for the hold-off). A forfeit
          falls through to the give-up branch below.
        - **Fresh election won, no readers left** (see
          `_writer_is_elected`): `mode` is promoted to
          `RedisLockMode.EXCLUSIVE` and the lock is held. This runs
          before the `fail_when_locked` check, so the winner of two
          non-blocking contenders takes a reader-free channel instead of
          raising. The loser's probe shows the winner as pending with a
          winning id or as already exclusive, and it raises, so exactly
          one of the two succeeds (#143).
        - **Fresh election won, readers still holding**: with
          `fail_when_locked` the lock genuinely cannot be taken without
          waiting for the readers, so everything is released and
          `AlreadyLocked` is raised, without ever setting
          `writer_elected`: this instance is about to leave the channel
          and must not advertise an election it will not use. A blocking
          caller instead remembers the win in `writer_elected` and keeps
          the subscription, so its `RedisLockMode.PENDING` record keeps
          new readers out while the existing ones drain, and its ping
          replies advertise the election so later writers defer.
        - **Inconclusive probe while already elected**: the subscription
          is kept and the caller retries. An elected writer must not
          drop its pending record over a single noisy probe. Doing so
          would let new readers in and could forfeit an election it had
          already won, since `release` clears `writer_elected`.
        - **Inconclusive probe because somebody left**: while the attempt
          has retries left, the subscription is kept and
          `_acquire_attempt` probes again at once, without sleeping. The
          one who left can be a holder that released, but under
          contention it is mostly a waiter backing off, whose worker
          answered this probe's ping and then dropped its subscription
          inside the count bracket. Backing off in turn let two waiters
          spoil each other's probes until both timed out with the
          channel free. This holds for readers and writers alike. The
          retry probes in full and needs this lock's own reply, since the
          one that left can be this lock's own subscription (see
          `_probe_with_departure_retries`). With the retries spent this
          falls through to the branch below.
        - **Anything else**: somebody incompatible is there, the
          election was lost or forfeited, or the probe was inconclusive
          for an unelected lock for another reason (an arrival, a count
          that moved before the ping, a silent subscriber) or after the
          retries for a departure. The subscription is dropped before
          retrying (`_unsubscribe`, which keeps the connection for the
          next attempt). That unsubscribe is the point rather than a
          detail: a waiter that stayed subscribed would keep inflating
          the subscriber count that everybody else's probe has to match
          exactly.

        With `fail_when_locked` the caller does not want to wait for a
        held channel, so a conclusive probe that reaches the give-up
        branch releases everything and raises. An inconclusive probe is
        different: it is noise, not contention, because nobody
        demonstrably holds the channel, so the attempt returns False and
        retries within the caller's timeout. That also lets a
        non-blocking acquire succeed right after reaping a crashed
        holder instead of failing spuriously. Callers that want a hard
        single attempt pass ``timeout=0``, which bounds the retry loop
        in `acquire` to one iteration.

        Args:
            holders: A conclusive probe result, or `None` when the probe
                could not determine the state of the channel.
            fail_when_locked: Give up on conclusive contention instead
                of waiting for the holders to leave.

        Returns:
            True when the lock is now held and `acquire` may return;
            False when the caller should retry.

        Raises:
            AlreadyLocked: `fail_when_locked` was set and a conclusive
                probe showed the channel actually held.
        """
        if holders is not None:
            resolution: bool | None = self._resolve_conclusive(
                holders,
                fail_when_locked,
            )
            if resolution is not None:
                return resolution
        elif self.writer_elected or self._ask_departure_retry():
            return False
        return self._give_up(holders, fail_when_locked)

    def _resolve_conclusive(
        self,
        holders: list[RedisLockHolder],
        fail_when_locked: bool,
    ) -> bool | None:
        """Resolve a conclusive probe, or leave it to the give-up branch.

        Args:
            holders: The holders of a conclusive probe.
            fail_when_locked: Forwarded to `_resolve_exclusive_writer`.

        Returns:
            True when the holders are compatible or the election let this
            writer in, False when the writer waits on, and `None` when
            the probe falls through to `_give_up`.

        Raises:
            AlreadyLocked: Propagated from `_resolve_exclusive_writer`.
        """
        if self._holders_are_compatible(holders):
            return True
        if self.flags == constants.LockFlags.EXCLUSIVE:
            return self._resolve_exclusive_writer(holders, fail_when_locked)
        return None

    def _ask_departure_retry(self) -> bool:
        """Ask for a probe at once after a departure, while retries last.

        Somebody left while the probe ran. Under contention that is
        mostly a waiter backing off: its worker stays subscribed until
        its poll returns, and the ping of this probe is what wakes it, so
        it leaves inside the count bracket. A holder that released looks
        the same. Backing off as well would let two waiters spoil each
        other's probes until both time out. The count only went down, so
        the subscription stays for a probe at once, which
        `_acquire_attempt` runs without sleeping. Staying across a sleep
        would let a slow waiter hold its pending record against
        everybody who arrives.

        Returns:
            True when a retry was asked for through `_retry_at_once`,
            False when the probe saw no departure or no retries are left.
        """
        if not self._probe_saw_departure or self._departure_retries <= 0:
            return False
        self._probe_saw_departure = False
        self._departure_retries -= 1
        self._retry_at_once = True
        return True

    def _give_up(
        self,
        holders: list[RedisLockHolder] | None,
        fail_when_locked: bool,
    ) -> bool:
        """Back off, and raise when a conclusive probe showed contention.

        Args:
            holders: The holders of the probe, or `None` when it was
                inconclusive.
            fail_when_locked: Raise `AlreadyLocked` after a full release
                when the probe was conclusive.

        Returns:
            False, so the caller retries.

        Raises:
            AlreadyLocked: `fail_when_locked` was set and the probe was
                conclusive.
        """
        self._back_off_unelected()
        if fail_when_locked and holders is not None:
            self.release()
            raise exceptions.AlreadyLocked()
        return False

    def _back_off_unelected(self) -> None:
        """Drop the subscription of a lock that is not elected, to retry.

        The give-up branch of `_resolve_lock_holders`, and the end of a
        probe that `_acquire_attempt` could not run again at once. A
        waiter that stayed subscribed between attempts would keep
        inflating the count everybody else's probe has to match, and its
        pending record would keep newcomers out while it sleeps.
        """
        with self._mode_lock:
            self.writer_elected = False
        self._unsubscribe()
        logger.debug('Redis lock %s unsubscribed to retry', self.holder_id)

    def _resolve_exclusive_writer(
        self,
        holders: list[RedisLockHolder],
        fail_when_locked: bool,
    ) -> bool | None:
        """Decide for an exclusive writer holding a conclusive probe.

        The election half of `_resolve_lock_holders`, split out so each
        method carries one decision. An incumbent (``writer_elected``
        set) never reruns the election: it keeps its win unless
        `_must_forfeit` says the probe outranks it. A fresh contender
        runs `_writer_is_elected`, and a winner promotes before the
        `fail_when_locked` check so a non-blocking writer can take a
        reader-free channel (#143).

        The incumbent promotes only once the probe is clear of both
        shared holders and undecided lower-id peers. A pending record
        carrying ``elected: false`` from a lower id is undecided
        because a ping reply is a snapshot that can be a full drain
        interval old: it cannot show whether that peer probed before or
        after this election became visible, so the peer may be about to
        promote on its own stale view. Holding the promotion for one
        round separates the cases, since a deferring peer has left the
        channel by the next probe and a promoting one shows up as
        exclusive or elected. Rerunning the election instead would
        reintroduce the usurpation this branch exists to prevent, and
        promoting anyway is exactly the double-holder interleaving the
        #143 review reproduced.

        The reply-staleness window around the uncontended fast path -
        a contender promoting on a stale reply answered between another
        writer's subscriber count and its fast-path promotion - is not
        this method's to close: every promotion this method makes, the
        `fail_when_locked` winners included, is verified against the
        live channel by `_confirm_exclusive_promotion` before `acquire`
        reports success, and the writer whose view was stale demotes
        there (#145). What the confirm does and does not cover is
        documented on that method.

        Both promotion sites take `_mode_lock` and `writer_elected` is
        assigned under it as well, so a ping answered by the worker
        thread can never observe the ``(mode, elected)`` pair halfway
        through a transition (see `channel_handler`).

        Args:
            holders: The holders returned by a conclusive probe,
                including this lock's own record.
            fail_when_locked: Give up on conclusive contention instead
                of waiting for the holders to leave.

        Returns:
            True when the lock is now held, False when the caller
            should keep the subscription and retry as an elected
            writer, or `None` when the election is lost or forfeited
            and `_resolve_lock_holders` should run its give-up branch.

        Raises:
            AlreadyLocked: `fail_when_locked` was set, the election was
                won, and shared holders still hold the lock, raised
                after a full `release` and without ever setting
                `writer_elected`.
        """
        shared_present: bool = any(
            holder.mode is RedisLockMode.SHARED for holder in holders
        )
        if self.writer_elected:
            if self._must_forfeit(holders):
                return None
            if shared_present:
                return False
            # A lower-id pending peer answering ``elected: false`` is
            # undecided: its reply cannot show whether it probed before
            # or after this election reached the wire, and a reply is
            # stale by up to a full drain interval. Promoting past it
            # could overlap with a promotion it made on its own stale
            # view, so hold the promotion for a round instead. A peer
            # that deferred unsubscribes right after its probe and is
            # gone from the next one, while a peer that elected or
            # promoted shows up as elected or exclusive and
            # `_must_forfeit` fires. Higher ids never win the sort, so
            # only lower ids need the wait.
            undecided_lower_id: bool = any(
                holder.holder_id != self.holder_id
                and holder.mode is RedisLockMode.PENDING
                and holder.elected is False
                and holder.holder_id < self.holder_id
                for holder in holders
            )
            if undecided_lower_id:
                return False
            with self._mode_lock:
                self.mode = RedisLockMode.EXCLUSIVE
            return True

        if not self._writer_is_elected(holders):
            return None
        if not shared_present:
            with self._mode_lock:
                self.writer_elected = True
                self.mode = RedisLockMode.EXCLUSIVE
            return True
        if fail_when_locked:
            self.release()
            raise exceptions.AlreadyLocked()
        with self._mode_lock:
            self.writer_elected = True
        return False

    def _confirm_probe_verdict(
        self,
        holders: list[RedisLockHolder],
    ) -> _ConfirmVerdict:
        """Judge one conclusive confirm probe of a freshly promoted writer.

        Runs with this lock already advertising
        `RedisLockMode.EXCLUSIVE` on the wire, so every rule reasons
        about what a *rival* record means next to a promotion that is
        now visible. The rules mirror `_must_forfeit`, applied to the
        post-promotion shape of the same conflicts:

        - A `RedisLockMode.SHARED` holder outranks the promotion. A
          reader can only coexist with an exclusive writer through a
          stale or churned sample on one of the two sides, and the
          reader holds without probing again, so the writer is the side
          that can still yield.
        - A `RedisLockMode.EXCLUSIVE` rival that is legacy or pre-4.2
          (`RedisLockHolder.elected` is `None`) outranks the promotion
          regardless of id: such a rival never runs a confirm probe, so
          it will not demote itself.
        - A 4.2 `RedisLockMode.EXCLUSIVE` rival resolves by the same
          deterministic rule two elected incumbents use: the lower id
          keeps, the higher id demotes. Seeing a lower id is a demote.
          A higher id is left to demote itself, which it does, because
          its own confirm cannot conclude while this lock is visible as
          pending (retry below) or as exclusive (this rule).
        - A `RedisLockMode.PENDING` peer with a lower id and no
          ``elected`` field runs portalocker 4.0 or 4.1: it wins the id
          sort, cannot be told to defer and will promote, so the
          promotion is given up at once, exactly like `_must_forfeit`
          rule 3.
        - A `RedisLockMode.PENDING` peer with a lower id that does
          speak 4.2 is undecided, the same ambiguity the #143 hold-off
          waits out: its reply cannot show whether its current probe
          predates this promotion, so it may be about to promote on a
          stale view. The round is inconclusive and the confirm asks
          again. By the next round the peer has either deferred (gone
          from the channel) or promoted (the exclusive rules above
          settle it).
        - Higher-id pending peers lose the sort against a visible
          exclusive record and defer on their own, so they do not block
          the confirmation.

        Args:
            holders: The holders returned by a conclusive probe,
                including this lock's own record.

        Returns:
            The verdict, with `_ConfirmVerdict.DEMOTE` taking
            precedence over `_ConfirmVerdict.RETRY` when both apply.
        """
        verdict: _ConfirmVerdict = _ConfirmVerdict.CONFIRMED
        for holder in holders:
            if holder.holder_id == self.holder_id:
                continue
            if holder.mode is RedisLockMode.SHARED:
                return _ConfirmVerdict.DEMOTE
            lower: bool = holder.holder_id < self.holder_id
            if holder.mode is RedisLockMode.EXCLUSIVE:
                if holder.legacy or holder.elected is None or lower:
                    return _ConfirmVerdict.DEMOTE
                continue
            if not lower:
                continue
            if holder.elected is None:
                return _ConfirmVerdict.DEMOTE
            verdict = _ConfirmVerdict.RETRY
        return verdict

    def _confirm_exclusive_promotion(
        self,
        connection: redis.client.Redis,
        fail_when_locked: bool,
    ) -> bool:
        """Verify a fresh exclusive promotion against the live channel.

        The promotion that led here was decided from ping replies, and
        a reply is a snapshot that can predate the peer's own fast-path
        promotion: the peer counted ``subscribers == 1`` moments
        earlier and promoted without ever probing, while its worker
        still answered this lock's ping as pending. Deciding from such
        a reply is how two writers end up exclusive at once (#145).
        This confirm runs after *every* promotion, fast path and
        election alike, with the new `RedisLockMode.EXCLUSIVE` record
        already visible on the wire: that visibility is what breaks the
        symmetry, because from now on every fresh probe any peer takes
        shows this lock as exclusive, and two freshly promoted rivals
        each see the other and resolve deterministically by holder id
        through `_confirm_probe_verdict`.

        A subscriber count of one on the first count of a round
        confirms without probing: ownership *is* the subscription, so a
        rival that promoted is necessarily still subscribed and counted,
        and while this lock's own subscription lives, the one counted is
        this lock. That single ``PUBSUB NUMSUB`` round trip is the
        entire cost on the uncontended fast path, which is why the
        confirm is unconditional rather than gated on a count-moved
        heuristic. A count of zero proves this lock's own subscription
        is gone and never confirms.

        Inconclusive rounds (a churning count, a silent subscriber, an
        undecided lower-id peer) are retried within an
        `unavailable_timeout` budget, never concluded from. A round
        spoiled by a departure probes again at once, and that probe
        needs this lock's own reply, since the one that left can be this
        lock's own subscription (see `_confirm_round`). A confirm
        that cannot reach one clean round demotes when the budget runs
        out: giving up a promotion that could not be verified is the
        safe direction, and costs one attempt in `acquire`'s retry
        loop. Under `fail_when_locked` that exhausted budget is
        terminal instead: the demotion releases fully and raises
        `AlreadyLocked`, even when every round was inconclusive noise
        rather than contention.

        This is a channel-level check and deliberately distinct from
        `_confirm_held`, the worker-death handshake: this method asks
        "is my promotion consistent with everybody else", the state
        handshake asks "is my own subscription still alive". The caller
        runs them in that order, so a subscription dying mid-confirm is
        caught before `acquire` reports success once the worker has
        read the dead socket.

        Three residues stay open, and they bound what "confirmed" means.
        A subscription the server drops after the last probe or count
        that saw it, and before the worker reads the dead socket, is
        granted: the count of one is then the rival alone, or the
        confirm probe had already concluded. `LOST` follows once the
        worker reads the socket, about a millisecond later on a reset
        and up to the socket timeout or health check on a silent
        partition.
        Count-preserving churn can still hide a subscribed rival from a
        single conclusive probe, this one included, but only when a
        join lands in the instant between the probe's count pre-check
        and its ping. Producing two confirmed holders needs that join
        to hide the rival from the one confirm that would otherwise
        demote, on top of the double promotion itself, so it is the
        product of two rare events. And a pre-4.2 rival that promotes
        on a stale view *after* this confirm concluded is not seen by
        anybody, since it never confirms. Among 4.2+ writers
        that ordering is impossible, because a rival mid-decision is
        still subscribed and therefore visible to this confirm as
        pending or exclusive.

        Args:
            connection: The command connection to count and probe on.
            fail_when_locked: Forwarded to the demotion: a non-blocking
                writer raises instead of retrying.

        Returns:
            True when the promotion stands. False when the writer
            demoted and the attempt should be retried.

        Raises:
            AlreadyLocked: `fail_when_locked` was set and the writer
                demoted, raised after a full `release`.
        """
        retries: int = _DEPARTURE_RETRIES
        for _ in self._timeout_generator(self.unavailable_timeout, None):
            verdict: _ConfirmVerdict
            verdict, retries = self._confirm_round(connection, retries)
            if verdict is _ConfirmVerdict.CONFIRMED:
                return True
            if verdict is _ConfirmVerdict.DEMOTE:
                break
        self._demote_unconfirmed_promotion(fail_when_locked)
        return False

    def _confirm_round(
        self,
        connection: redis.client.Redis,
        retries: int,
    ) -> tuple[_ConfirmVerdict, int]:
        """Run one round of `_confirm_exclusive_promotion`.

        A round counts the subscribers and probes them. A probe spoiled
        by a departure is run again at once, at most `retries` times per
        confirm, because a rival that backs off leaves inside the probe
        its own worker just answered, and a confirm that waited a round
        would meet the rival's next probe instead. The one that left can
        also be this lock's own subscription, which the worker has not
        noticed yet, so a probe run again takes no shortcut on a count of
        one or less and counts only with this lock's own reply among the
        answers. Without that reply the round is inconclusive, and the
        wait for the next round gives the worker time to notice a dead
        subscription, which `_confirm_held` then refuses. A count of zero
        is inconclusive in every round, since it proves this lock's own
        subscription is gone.

        Args:
            connection: The command connection to count and probe on.
            retries: Immediate probes left for this confirm.

        Returns:
            The verdict of the round, `_ConfirmVerdict.RETRY` when it was
            inconclusive, and the immediate probes left.
        """
        after_departure: bool = False
        while True:
            subscribers: int = self._get_subscriber_count(connection)
            if subscribers < 1:
                # This lock is subscribed, so a count of zero proves its
                # own subscription is gone, whatever came before it.
                return _ConfirmVerdict.RETRY, retries
            if subscribers == 1 and not after_departure:
                return _ConfirmVerdict.CONFIRMED, retries
            holders: list[RedisLockHolder] | None = self._collect_lock_holders(
                connection,
                subscribers,
                self.unavailable_timeout,
            )
            if holders is None:
                if not self._probe_saw_departure or retries <= 0:
                    return _ConfirmVerdict.RETRY, retries
                self._probe_saw_departure = False
                retries -= 1
                after_departure = True
                continue
            if after_departure and self._lacks_own_reply(holders):
                logger.debug(
                    'Redis lock %s confirm probe lacks its own reply',
                    self.holder_id,
                )
                return _ConfirmVerdict.RETRY, retries
            verdict: _ConfirmVerdict = self._confirm_probe_verdict(holders)
            logger.debug(
                'Redis lock %s confirm probe verdict=%s holders=%r',
                self.holder_id,
                verdict.value,
                holders,
            )
            return verdict, retries

    def _demote_unconfirmed_promotion(self, fail_when_locked: bool) -> None:
        """Give up a promotion the confirm probe could not stand behind.

        The mirror of the give-up branch in `_resolve_lock_holders`,
        with the mode rolled back first: the lock is advertising
        `RedisLockMode.EXCLUSIVE`, so the record returns to
        `RedisLockMode.PENDING` (forgetting any election, exactly like
        a forfeit) before the subscription is dropped. The next attempt
        then rejoins as a fresh contender, and the rival that outranked
        this promotion is visible to that attempt's ordinary probe.

        Args:
            fail_when_locked: When set, the demotion is terminal for
                this acquisition: everything is released and
                `AlreadyLocked` is raised, mirroring how a conclusive
                lost election ends a non-blocking acquire.

        Raises:
            AlreadyLocked: `fail_when_locked` was set, raised after the
                full release.
        """
        with self._mode_lock:
            self.mode = RedisLockMode.PENDING
            self.writer_elected = False
        self._unsubscribe()
        logger.debug(
            'Redis lock %s demoted an unconfirmed promotion to retry',
            self.holder_id,
        )
        if fail_when_locked:
            self.release()
            raise exceptions.AlreadyLocked()

    def acquire(
        self,
        timeout: float | None = None,
        check_interval: float | None = None,
        fail_when_locked: bool | None = None,
    ) -> RedisLock:
        """Acquire the lock, retrying until it is free or time runs out.

        Every attempt subscribes to the channel if this lock is not
        subscribed already, then either takes the lock outright or hands
        a probe result to `_resolve_lock_holders`:

        1. Count the subscribers. Being the only one means nobody else is
           on the channel, so the lock is free and is taken immediately;
           an exclusive lock promotes itself from `RedisLockMode.PENDING`
           to `RedisLockMode.EXCLUSIVE` here. This is the uncontended
           fast path and costs one round trip.
        2. Otherwise probe the channel with `_collect_lock_holders` and
           let `_resolve_lock_holders` decide.
        3. A writer that promoted - on either path - verifies the
           promotion against the live channel with
           `_confirm_exclusive_promotion` and demotes when a rival
           promoted on an equally stale view and outranks it. On the
           fast path this costs one extra subscriber count.

        A failed attempt normally unsubscribes again, so the next
        iteration subscribes from scratch; an elected writer is the
        exception and holds on to its subscription between attempts.

        Either way, success is only reported after `_confirm_held`
        verified - under the state lock the worker's failure handler
        also takes, and after the channel-level confirm above - that
        the keep-alive worker is still alive and recorded no error. A
        subscription that died in the microseconds after the winning
        probe therefore costs one attempt instead of producing a lock
        that is held in this process's imagination only.

        `fail_when_locked` means the caller will not wait for a held
        channel: the first conclusive probe showing the lock actually
        held raises `AlreadyLocked` instead of polling the holder until
        the timeout expires. A writer that wins the election on a
        channel with no readers left is not blocked by anybody, so it
        takes the lock rather than raising, and exactly one of two
        non-blocking contenders succeeds on a free channel (#143).
        Inconclusive probes are noise rather than contention and are
        retried within the timeout. Pass ``timeout=0`` to bound a
        non-blocking acquisition to exactly one attempt.

        Transient connection trouble while merely *waiting* is scoped
        to the attempt (#141): a subscribe or probe that fails with a
        ``redis_exceptions.ConnectionError`` or ``TimeoutError``, and a
        keep-alive worker that dies before the lock is held, all count
        as one failed attempt and are retried within the timeout
        budget. Any other subscribe or probe failure releases
        everything first and then propagates, with the lock left
        inactive, off the channel and usable again - an error may
        never strand a live subscription behind a failed ``acquire``,
        because such a zombie record would block every other writer
        until someone released this instance by hand.

        Calling this on an instance whose previous hold ended in a loss
        resets it: the recorded error is consumed, the dead
        subscription is torn down, and the acquisition proceeds from
        scratch.

        Args:
            timeout: Seconds to keep retrying. Defaults to the instance's
                `timeout`, itself defaulting to `utils.DEFAULT_TIMEOUT`.
                Zero still makes exactly one attempt.
            check_interval: Base seconds to wait between attempts,
                jittered by `_timeout_generator`. Defaults to the
                instance's `check_interval`.
            fail_when_locked: Raise `AlreadyLocked` on the first
                conclusive probe that shows the channel held, instead of
                waiting for the holders to leave. Defaults to the
                instance's `fail_when_locked`.

        Returns:
            This lock, so ``with RedisLock(...) as lock`` binds the lock
            itself rather than a file handle.

        Raises:
            ~portalocker.exceptions.AlreadyLocked: The timeout expired
                without acquiring the lock, or `fail_when_locked` was set
                and a conclusive probe showed the channel held.
            ~portalocker.exceptions.LockException: This instance is
                already holding a lock. A `RedisLock` is not reentrant
                and holds at most one lock at a time; use a second
                instance, which gets its own `holder_id`. A single
                instance is not thread-safe either: two threads racing
                `acquire` on one instance can both pass this guard.
                Before 4.2.0 this misuse raised `AssertionError`, which
                ``python -O`` strips.

        Example:
            >>> import fakeredis
            >>> import portalocker
            >>> connection = fakeredis.FakeStrictRedis(
            ...     server=fakeredis.FakeServer(), decode_responses=True
            ... )
            >>> lock = portalocker.RedisLock(
            ...     'some_channel', connection=connection
            ... )
            >>> lock.acquire(timeout=1) is lock
            True
            >>> lock.release()
        """
        effective_timeout: float = typing.cast(
            'float',
            utils.coalesce(timeout, self.timeout, 0.0),
        )
        effective_check_interval: float = typing.cast(
            'float',
            utils.coalesce(check_interval, self.check_interval, 0.0),
        )
        effective_fail_when_locked: bool = typing.cast(
            'bool',
            utils.coalesce(fail_when_locked, self.fail_when_locked, False),
        )

        if self.lost:
            # The previous hold ended in a revocation; consume it so the
            # instance is reusable, as documented above.
            self._abandon_failed_attempt()
        if self.pubsub is not None:
            raise exceptions.LockException('This lock is already active')
        with self._state_lock:
            self._lost_error = None
            self._lock_state = _LockState.ACQUIRING
            # A fresh acquisition consumes the previous grant's fencing
            # token. The token of the grant this acquire produces is
            # drawn in `_draw_fence_token`.
            self._fence_token = None
            self._foreign_subscribers_warned = False
        if self.flags == constants.LockFlags.EXCLUSIVE:
            with self._mode_lock:
                self.mode = RedisLockMode.PENDING
                self.writer_elected = False
        try:
            connection: redis.client.Redis = self.get_connection()
            deadline: float = time.monotonic() + effective_timeout
            # Read by `_acquire_attempt`, which keeps the two-argument
            # call that subclasses and tests of 4.4.2 replace.
            self._attempt_deadline = deadline
            first_attempt: bool = True
            for _ in self._timeout_generator(
                effective_timeout,
                effective_check_interval,
            ):
                if not first_attempt and time.monotonic() >= deadline:
                    break
                first_attempt = False
                if self._acquire_attempt(
                    connection, effective_fail_when_locked
                ):
                    return self
        except BaseException:
            # Cancellation can arrive during subscription setup or while
            # an elected writer waits between attempts. Neither site is
            # covered by the probe's rollback.
            self._roll_back_terminal_acquire_failure()
            raise
        finally:
            self._attempt_deadline = None

        self.release()
        raise exceptions.AlreadyLocked()

    def _acquire_attempt(
        self,
        connection: redis.client.Redis,
        fail_when_locked: bool,
        deadline: float | None = None,
    ) -> bool:
        """Run one iteration of `acquire`'s retry loop.

        Ensures a live subscription exists (abandoning one whose worker
        died while waiting, see `_waiting_attempt_failed`), then runs
        the probe half through `_probe_and_decide`.

        Once the subscription is live, this instance is a counted,
        ping-answering participant on the channel, so an error leaving
        this method must never strand that subscription: a stranded one
        is a zombie pending record that blocks every other writer while
        this instance refuses its next ``acquire`` as already active.
        A probe error that is mere connection weather therefore burns
        this attempt (`_abandon_failed_attempt`, same as a transient
        subscribe failure), and everything else - `AlreadyLocked` from
        `_resolve_lock_holders` excepted, which already released - runs
        a full `release` before propagating, interrupts included.

        A probe that a departing subscriber made inconclusive is run
        again at once, up to `_DEPARTURE_RETRIES` times, while the
        deadline has not passed (see `_resolve_lock_holders`). A retry
        that cannot run any more ends in the ordinary back-off, so the
        lock never sleeps on the channel unelected. Without a deadline
        nothing is retried, so ``acquire(timeout=0)`` stays one probe.

        Args:
            connection: The command connection of this acquisition.
            fail_when_locked: Forwarded to `_resolve_lock_holders`.
            deadline: `time.monotonic` value after which no probe is run
                again at once. `None` takes the deadline of the `acquire`
                that runs this attempt, and outside one disables the
                retry.

        Returns:
            True when the lock is now held and confirmed. False when
            this attempt failed and `acquire` should retry within its
            timeout budget.

        Raises:
            AlreadyLocked: Propagated from `_resolve_lock_holders` when
                `fail_when_locked` is set and the channel is
                conclusively held, after its own release.
            BaseException: A non-transient subscription or probe
                failure, re-raised after the terminal rollback.
        """
        if self.pubsub is not None and self._waiting_attempt_failed():
            # The worker backing the previous attempt died while we
            # were merely waiting; that attempt is over, nothing
            # more (#141).
            self._abandon_failed_attempt()
        if self.pubsub is None and not self._try_subscribe(connection):
            return False
        if deadline is None:
            deadline = self._attempt_deadline
        try:
            return self._probe_with_departure_retries(
                connection,
                fail_when_locked,
                deadline,
            )
        except exceptions.AlreadyLocked:
            # `_resolve_lock_holders` ran the terminal release before
            # raising; there is nothing left to roll back.
            raise
        except BaseException as error:
            if _is_transient_connection_error(error):
                logger.warning(
                    'Redis lock %s lost its command connection while '
                    'probing channel %r, the attempt is retried within '
                    'the timeout',
                    self.holder_id,
                    self.channel,
                    exc_info=True,
                )
                self._abandon_failed_attempt()
                return False
            self._roll_back_terminal_acquire_failure()
            raise

    def _probe_with_departure_retries(
        self,
        connection: redis.client.Redis,
        fail_when_locked: bool,
        deadline: float | None,
    ) -> bool:
        """Run `_probe_and_decide`, again at once after a departure.

        `_resolve_lock_holders` asks for a probe at once through
        `_retry_at_once` and counts the retries down in
        `_departure_retries`. A retry that the deadline does not allow
        (or that has no deadline) ends in `_back_off_unelected`, so the
        lock never sleeps on the channel unelected.

        The departure can have been this lock's own subscription, which
        the worker has not noticed yet. A retry therefore runs with
        `_departure_retry_running` set: `_probe_and_decide` takes no fast
        path on a count of one, which could be the rival's alone, and a
        probe whose answers lack this lock's own reply decides nothing
        and backs off.

        Args:
            connection: The command connection of this acquisition.
            fail_when_locked: Forwarded to `_probe_and_decide`.
            deadline: `time.monotonic` value after which no probe is run
                again. `None` disables the retry.

        Returns:
            The outcome of the last `_probe_and_decide`.
        """
        self._departure_retries = _DEPARTURE_RETRIES
        self._retry_at_once = False
        try:
            outcome: bool = self._probe_and_decide(
                connection, fail_when_locked
            )
            while not outcome and self._retry_at_once:
                self._retry_at_once = False
                if deadline is None or time.monotonic() >= deadline:
                    self._back_off_unelected()
                    break
                self._departure_retry_running = True
                outcome = self._probe_and_decide(connection, fail_when_locked)
                self._departure_retry_running = False
        finally:
            self._departure_retries = 0
            self._retry_at_once = False
            self._departure_retry_running = False
        return outcome

    def _probe_and_decide(
        self,
        connection: redis.client.Redis,
        fail_when_locked: bool,
    ) -> bool:
        """Probe the channel and turn the result into an attempt outcome.

        The decision half of `_acquire_attempt`, run under its rollback
        protection: takes the uncontended fast path or hands a probe to
        `_resolve_lock_holders`, verifies an exclusive promotion
        against the live channel through
        `_confirm_exclusive_promotion`, draws the optional fencing
        token through `_draw_fence_token`, and finally confirms the
        win through `_confirm_or_abandon`. The confirm probe runs for
        every exclusive promotion - the fast path and both election
        paths - because each of them decides from information that can
        be a reply-staleness window old. A shared join needs no
        confirm, since readers admit each other and a conclusive probe
        of pure readers has no promotion in it to race, and it draws
        no fencing token either (see `fence_token`).

        Args:
            connection: The command connection of this acquisition.
            fail_when_locked: Forwarded to `_resolve_lock_holders` and
                to the confirm probe's demotion.

        Returns:
            True when the lock is now held and confirmed, False when
            the attempt failed.

        Raises:
            AlreadyLocked: Propagated from `_resolve_lock_holders` or
                from a `fail_when_locked` confirm demotion when the
                channel is conclusively held.
        """
        subscribers: int = self._get_subscriber_count(connection)
        logger.debug(
            'Redis lock %s mode=%s observed %d subscribers',
            self.holder_id,
            self.mode.value,
            subscribers,
        )
        if not self._take_or_resolve(
            connection,
            subscribers,
            fail_when_locked,
        ):
            return False
        if self.flags == constants.LockFlags.EXCLUSIVE and not (
            self._grant_exclusive(connection, fail_when_locked)
        ):
            return False
        return self._confirm_or_abandon()

    def _take_or_resolve(
        self,
        connection: redis.client.Redis,
        subscribers: int,
        fail_when_locked: bool,
    ) -> bool:
        """Take the uncontended fast path, or probe and resolve.

        A count of one outside a retry after a departure is this lock
        alone: an exclusive lock promotes itself and a shared one joins
        without probing. Any other count is probed and handed to
        `_resolve_lock_holders`. A retry after a departure always probes,
        and its probe decides nothing without this lock's own reply (see
        `_probe_with_departure_retries`).

        Args:
            connection: The command connection of this acquisition.
            subscribers: The subscriber count `_probe_and_decide` took.
            fail_when_locked: Forwarded to `_resolve_lock_holders`.

        Returns:
            True when the attempt may go on to its confirms, False when
            it failed.

        Raises:
            AlreadyLocked: Propagated from `_resolve_lock_holders`.
        """
        if subscribers == 1 and not self._departure_retry_running:
            if self.flags == constants.LockFlags.EXCLUSIVE:
                with self._mode_lock:
                    self.mode = RedisLockMode.EXCLUSIVE
            return True
        holders: list[RedisLockHolder] | None = self._collect_lock_holders(
            connection,
            subscribers,
            self.unavailable_timeout,
        )
        logger.debug(
            'Redis lock %s observed holders=%r',
            self.holder_id,
            holders,
        )
        if self._departure_retry_running and self._lacks_own_reply(holders):
            # The departure that led to this retry can have been this
            # lock's own subscription, and then the count is the
            # rival's alone. A probe without this lock's own reply
            # decides nothing for it, so it backs off.
            logger.debug(
                'Redis lock %s retried probe lacks its own reply',
                self.holder_id,
            )
            holders = None
        return self._resolve_lock_holders(holders, fail_when_locked)

    def _lacks_own_reply(
        self,
        holders: list[RedisLockHolder] | None,
    ) -> bool:
        """Whether a concluded probe has no reply from this lock.

        Args:
            holders: The holders of a probe, or `None` when the probe
                was inconclusive.

        Returns:
            True when the probe concluded and none of its holders is
            this lock. An inconclusive probe lacks nothing here.
        """
        return holders is not None and all(
            holder.holder_id != self.holder_id for holder in holders
        )

    def _grant_exclusive(
        self,
        connection: redis.client.Redis,
        fail_when_locked: bool,
    ) -> bool:
        """Confirm an exclusive promotion and draw its fencing token.

        Runs `_confirm_exclusive_promotion`, then `_draw_fence_token` and
        `_confirm_fenced_grant`. A refused fenced confirm abandons the
        attempt through `_abandon_failed_attempt`.

        Args:
            connection: The command connection of this acquisition.
            fail_when_locked: Forwarded to the confirm probe's demotion.

        Returns:
            True when the promotion stands, False when the attempt
            failed.

        Raises:
            AlreadyLocked: Propagated from a `fail_when_locked` confirm
                demotion.
        """
        if not self._confirm_exclusive_promotion(
            connection,
            fail_when_locked,
        ):
            return False
        self._draw_fence_token(connection)
        try:
            confirmed: bool = self._confirm_fenced_grant(connection)
        except BaseException:
            # The confirm waits for a reply, and an error out of
            # that wait would leave `acquire` with the token of a
            # grant that did not happen. A confirm that is refused
            # gives the token up through `_abandon_failed_attempt`
            # below, and one that raises gives it up here, before
            # the error reaches a rollback. The clear is around the
            # confirm and no wider: the rollback is a `release`,
            # which keeps the token of a hold that was granted, and
            # an error from anywhere else between the draw and the
            # grant leaves the token as it did before the confirm
            # existed.
            with self._state_lock:
                self._fence_token = None
            raise
        if not confirmed:
            self._abandon_failed_attempt()
            return False
        return True

    def _confirm_fenced_grant(self, connection: redis.client.Redis) -> bool:
        """Prove the subscription outlived the token draw, or give up.

        Runs right after `_draw_fence_token` and only with fencing
        enabled. The ``INCR`` runs on the command connection, so by
        itself it says nothing about whether this holder's subscription
        - the lock - was still alive at the server when the token was
        drawn: a subscription that died in the window between the
        confirm probe and the ``INCR`` would hand a stale holder a
        token newer than the writer that replaced it. Redis executes
        one connection's commands in order, so an echo of a ping
        published on that same connection *after* the ``INCR``,
        delivered back through the held subscription, proves the
        subscription existed when the ``INCR`` ran, and any writer that
        acquired after it died necessarily drew a later token.

        The wait is bounded by `unavailable_timeout`, the protocol's
        bound on how long a healthy holder may take to answer a ping.
        A holder whose subscription is already gone gets no echo and
        abandons the attempt; the token it burned is a harmless gap in
        the counter, as `_draw_fence_token` documents.

        Args:
            connection: The command connection the token was drawn on.

        Returns:
            True when the grant is confirmed live, False when the
            attempt must be abandoned.
        """
        if not self.fencing:
            return True
        try:
            echoed: bool = self._await_own_echo(
                connection,
                self.unavailable_timeout,
                None,
                _LockState.ACQUIRING,
            )
        except _SelfCheckAbandoned:
            return False
        if not echoed:
            logger.warning(
                'Redis lock %s drew fence token %r on channel %r but its '
                'subscription did not echo afterwards, abandoning the '
                'attempt',
                self.holder_id,
                self.fence_token,
                self.channel,
            )
        return echoed

    def _try_subscribe(self, connection: redis.client.Redis) -> bool:
        """Subscribe for one attempt, absorbing transient failures.

        A subscribe that dies with a connection or timeout error is the
        waiter-side blip `acquire` promises to tolerate: the rollback
        inside `_start_subscription` already ran (keeping the command
        connection alive for the retry, which is what keeps the ping
        handler answerable after the blip), so this only logs and
        reports the attempt as failed. Every other error propagates,
        because an unexpected failure should surface rather than burn
        the whole timeout retrying it, and on that terminal path a full
        `release` runs first so a lock-created command connection is
        closed exactly when nobody is going to retry on it.

        Not every ``ConnectionError`` is a blip: redis-py derives its
        credential and pool-exhaustion failures from it, and those
        repeat identically on every retry, so
        `_is_transient_connection_error` routes them onto the same
        terminal path. A wrong password therefore raises
        ``AuthenticationError`` promptly instead of burning the whole
        timeout and ending in a misleading ``AlreadyLocked``.

        Args:
            connection: The command connection to derive the
                subscription client from.

        Returns:
            True when the subscription is live, False when the attempt
            failed transiently and should be retried.

        Raises:
            Exception: The non-transient subscription failure, re-raised
                after the terminal cleanup. A cleanup failure is logged
                so it cannot replace the original error.
        """
        try:
            self._start_subscription(connection)
        except Exception as error:
            if not _is_transient_connection_error(error):
                self._roll_back_terminal_acquire_failure()
                raise
            logger.warning(
                'Redis lock %s could not subscribe, retrying within the '
                'timeout',
                self.holder_id,
                exc_info=True,
            )
            return False
        return True

    def _roll_back_terminal_acquire_failure(self) -> None:
        """Restore the fully inactive state before an error propagates.

        The terminal arm shared by `_try_subscribe` and
        `_acquire_attempt`: when a subscription or probe failure is
        about to leave `acquire`, a full `release` runs so the
        subscription stops being counted and a lock-created command
        connection is closed exactly when nobody is going to retry on
        it. A cleanup failure is logged so it cannot replace the
        original error, which the caller re-raises.
        """
        try:
            self.release()
        except Exception:
            logger.warning(
                'Redis lock %s failed to roll back after a failed '
                'subscription',
                self.holder_id,
                exc_info=True,
            )

    def _confirm_or_abandon(self) -> bool:
        """Confirm a won attempt, or abandon it for the next round.

        Wraps `_confirm_held` so every `acquire` success site treats a
        refused confirmation the same way: the attempt is consumed by
        `_abandon_failed_attempt` and the retry loop carries on.

        Returns:
            True when the lock is held, False when the attempt failed at
            the last moment and was cleaned up.
        """
        if self._confirm_held():
            return True
        self._abandon_failed_attempt()
        return False

    @property
    def fence_key(self) -> str:
        """Name of the key the fencing counter lives in.

        One counter per channel, shared by every fencing-enabled
        writer on it, so tokens drawn by different processes are
        ordered by the same ``INCR``. The key never expires, by
        design: monotonicity has to survive idle periods, so `release`
        deliberately leaves it behind and nothing in this class ever
        deletes it. Delete it by hand only when no fenced resource
        remembers a token from it any more, because a reset counter
        hands out tokens that stale resources would consider current.

        The key lives in the logical database the command connection
        selected, while the channel itself is shared across databases,
        so every fencing writer on a channel must use the same ``db``
        or their tokens come from different counters.

        Returns:
            ``<channel>-fence``.

        Example:
            >>> from portalocker import redis
            >>> redis.RedisLock('some_channel', fencing=True).fence_key
            'some_channel-fence'

        .. versionadded:: 4.2.0
        """
        return f'{self.channel}-fence'

    @property
    def fence_token(self) -> int | None:
        """Token of the current fenced grant, or the most recent one.

        `None` until this lock - constructed with ``fencing=True`` and
        exclusive flags - completes an exclusive grant, and from then
        on the token drawn for that grant. The value deliberately
        survives a loss and a `release`, so bare
        ``acquire()``/``release()`` callers and forensic logging can
        still read which token the hold carried. The next `acquire`
        resets it to `None`. With fencing, the drawn token is readable
        while the confirm of the grant waits, and the property is
        `None` once `acquire` has raised out of that confirm. With
        fencing enabled the lock is never reported held without a
        token, because the token is drawn before `_confirm_held` runs.

        Shared holders never carry a token, ``fencing=True`` or not:
        shared grants coexist, so a per-grant monotonic token would
        order nothing. Fencing is a writer-side guarantee.

        The guarantee is also only as wide as the writers that
        participate: a holder running portalocker 4.1 or older, or a
        4.2+ writer constructed without ``fencing=True``, takes the
        channel without bumping the counter, so the tokens order
        exactly the exclusive grants of fencing-enabled writers and
        nothing else. Mixed channels degrade silently, which is one of
        the reasons fencing is opt-in.

        Returns:
            The token, or `None` when no fenced grant happened since
            the last `acquire` started.

        Example:
            >>> import fakeredis
            >>> import portalocker
            >>> connection = fakeredis.FakeStrictRedis(
            ...     server=fakeredis.FakeServer(), decode_responses=True
            ... )
            >>> lock = portalocker.RedisLock(
            ...     'fenced_channel', connection=connection, fencing=True
            ... )
            >>> lock.fence_token is None
            True
            >>> with lock:
            ...     lock.fence_token
            1
            >>> lock.fence_token  # survives release until the next acquire
            1

        .. versionadded:: 4.2.0
        """
        with self._state_lock:
            return self._fence_token

    def _draw_fence_token(self, connection: redis.client.Redis) -> None:
        """Draw the fencing token for a just-confirmed exclusive grant.

        Runs after `_confirm_exclusive_promotion` and before
        `_confirm_held`, which is what upholds the fencing invariant:
        with fencing enabled the lock can never report held without a
        token, because an ``INCR`` that fails leaves the state at
        `_LockState.ACQUIRING` and the attempt never confirms.

        The failure discipline is `_acquire_attempt`'s, shared with
        every other command on the acquire path: a transient
        connection error burns this attempt and the retry draws a
        fresh token (a token possibly burned by the failed attempt is
        a gap in the counter, which monotonicity does not mind), while
        anything else - most likely a ``WRONGTYPE`` reply because
        something unrelated wrote to `fence_key` - releases everything
        and propagates, since it would repeat identically on every
        retry and burning the timeout on it would end in a misleading
        ``AlreadyLocked``.

        A no-op when `fencing` is disabled. Only exclusive grants
        reach this method, since shared joins return earlier in
        `_probe_and_decide`.

        Args:
            connection: The command connection to run ``INCR`` on.

        Raises:
            Exception: Whatever ``INCR`` raised, unhandled here.
        """
        if not self.fencing:
            return
        token: int = int(connection.incr(self.fence_key))
        with self._state_lock:
            self._fence_token = token
        logger.debug(
            'Redis lock %s drew fence token %d on channel %r',
            self.holder_id,
            token,
            self.channel,
        )

    def probe(
        self,
        timeout: float | None = None,
    ) -> list[RedisLockHolder]:
        """Report who currently holds the channel, changing nothing.

        The read-only companion to `acquire` and the replacement for the
        deprecated `check_or_kill_lock`: it publishes the same liveness
        ping a real acquisition would, collects the answers, and stops
        there. No connection is killed, no subscription outlives the
        call, and the lock's own state does not change, so this is safe
        to run against a channel in production to see who is on it.

        When this lock currently holds the channel its own record is
        part of the answer, since its keep-alive worker answers the ping
        like any other holder's.

        The answers are read on a private client the lock derives from
        the connection's pool (see `_get_response_client`), not through
        ``pubsub()`` of the connection itself as in 4.4.2, so a wrapper
        or test double around that method does not see them. A
        connection whose pool cannot be cloned is read directly.

        Args:
            timeout: Seconds to wait for the holders to answer,
                defaulting to `unavailable_timeout`. Inconclusive probes
                are retried within this budget.

        Returns:
            One `RedisLockHolder` per subscriber, or an empty list when
            nobody is subscribed to the channel.

        Raises:
            ~portalocker.exceptions.LockException: The channel stayed
                inconclusive for the whole timeout: subscribers kept
                joining or leaving mid-probe, or a counted subscriber
                never answered. An unanswered probe is deliberately not
                reported as an empty channel, because treating it as
                one is exactly the misreading that hands out double
                locks; `acquire` is the code path that may reap such a
                silent subscriber.

        Example:
            >>> import fakeredis
            >>> import portalocker
            >>> connection = fakeredis.FakeStrictRedis(
            ...     server=fakeredis.FakeServer(), decode_responses=True
            ... )
            >>> lock = portalocker.RedisLock(
            ...     'probed_channel', connection=connection
            ... )
            >>> lock.probe()
            []
            >>> _ = lock.acquire()
            >>> [holder.mode.value for holder in lock.probe()]
            ['exclusive']
            >>> lock.release()

        .. versionadded:: 4.2.0
        """
        effective_timeout: float = (
            timeout if timeout is not None else self.unavailable_timeout
        )
        connection: redis.client.Redis = self.get_connection()
        for _ in self._timeout_generator(effective_timeout, None):
            subscribers: int = self._get_subscriber_count(connection)
            if subscribers == 0:
                return []
            holders: list[RedisLockHolder] | None = self._collect_lock_holders(
                connection,
                subscribers,
                effective_timeout,
                reap=False,
            )
            if holders is not None:
                return holders
        raise exceptions.LockException(
            exceptions.LockException.LOCK_FAILED,
            f'Redis lock channel {self.channel!r} could not be probed '
            f'conclusively within {effective_timeout} seconds',
        )

    def check_or_kill_lock(
        self,
        connection: redis.client.Redis,
        timeout: float,
    ) -> bool | None:
        """Ask whether anyone is alive on the channel, and reap if not.

        .. deprecated:: 4.2.0
            Use `probe` for a read-only view of the channel; the
            reaping of crashed holders happens inside `acquire`, where
            the protocol's timeout discipline protects live-but-slow
            holders from a caller-chosen timeout. This method will be
            removed in portalocker 5.0.0.

        The public liveness check from before 4.0.0. `acquire` no longer
        uses it: it probes with `_collect_lock_holders` and reaps with
        `_kill_unavailable_locks`, which understand individual holders
        and lock modes. This method predates holder ids and answers only
        the coarser question "is anybody answering on this channel?".

        The ping is published only after the subscription's own
        confirmation frame has been consumed, or the wait for it times
        out. Redis queues a ``subscribe`` confirmation the moment a
        subscription is made; before 4.0.0 the reply poll accepted any
        message, so that confirmation was read as a reply, a crashed
        holder was reported as alive and stale locks were never reaped.
        The poll below now also requires ``type == 'message'``, and
        draining the confirmation first guarantees that the subscription
        is active before the ping goes out, so a real reply cannot be
        published into a subscription that is not listening yet.

        Note:
            The reap step matches ``CLIENT LIST`` entries against
            `client_name`, which since 4.0.0 carries this instance's own
            `holder_id`. On a live server that name identifies only this
            lock's own connection, so another process's crashed holder is
            not matched here; reaping across holders is what
            `_kill_unavailable_locks` does during `acquire`.

        Args:
            connection: The connection to probe and to reap on.
            timeout: Seconds to wait for the subscribe confirmation and,
                separately, for a reply, so a fully silent channel can
                take up to twice this long.

        Returns:
            True as soon as any reply arrives. `None` when nothing
            answered in time, after killing the matching pubsub
            connections. False is never returned.

        Warns:
            DeprecationWarning: Always, naming `probe` as the
                replacement.
        """
        warnings.warn(
            'check_or_kill_lock is deprecated and will be removed in '
            'portalocker 5.0.0; use probe() for a read-only view of the '
            'channel. Crashed holders are reaped inside acquire().',
            DeprecationWarning,
            stacklevel=2,
        )
        # Random channel name to get messages back from the lock
        response_channel = f'{self.channel}-{random.random()}'
        check_interval = min(self.thread_sleep_time, timeout / 10)

        pubsub = self._get_pubsub(connection)
        try:
            pubsub.subscribe(response_channel)

            # Consume the subscribe-confirmation message *before* pinging.
            # Redis queues a confirmation the moment we subscribe; if it were
            # left in the buffer the poll below would treat it as a pong and
            # wrongly report the holder as alive. Waiting for it here also
            # guarantees the subscription is active before we publish, so the
            # pong sent in response to our ping cannot be dropped.
            for _ in self._timeout_generator(timeout, check_interval):
                confirmation = typing.cast(
                    'dict[str, typing.Any] | None',
                    pubsub.get_message(timeout=check_interval),
                )
                if confirmation and confirmation.get('type') == 'subscribe':
                    break

            connection.publish(
                self.channel,
                json.dumps(
                    dict(
                        response_channel=response_channel,
                        message='ping',
                    ),
                ),
            )

            for _ in self._timeout_generator(timeout, check_interval):
                message = typing.cast(
                    'dict[str, typing.Any] | None',
                    pubsub.get_message(timeout=check_interval),
                )
                if message and message.get('type') == 'message':
                    return True

            clients: list[dict[str, str]] = connection.client_list('pubsub')
            for client_ in clients:
                if client_.get('name') == self.client_name:
                    logger.warning(
                        'Killing unavailable redis client: %r',
                        client_,
                    )
                    connection.client_kill_filter(client_.get('id'))
            return None
        finally:
            pubsub.close()

    def _in_subscribing_process(self) -> bool:
        """Report whether this process created the current subscription.

        A forked child inherits the lock object together with the
        parent's sockets, so a teardown running in the child must not
        talk to them: an UNSUBSCRIBE sent over the inherited socket
        releases the *parent's* lock, and the parent - whose connection
        stays perfectly healthy - is never told (redis-py's connection
        pools guard the same hazard with their ``_checkpid`` dance).
        `_unsubscribe` and `release` therefore only drop local
        references when this returns False.

        Returns:
            True when no subscription exists or the current pid is the
            one `_start_subscription` recorded, so socket teardown is
            safe. False in a process that inherited the subscription
            through ``fork``.
        """
        subscription_pid: int | None = self._subscription_pid
        return subscription_pid is None or subscription_pid == os.getpid()

    def _unsubscribe(self) -> None:
        """Drop the subscription but keep the command connection.

        Stops and joins the keep-alive thread, closes the pubsub
        (unsubscribing first when the pubsub still owns a connection),
        and closes the dedicated subscription client and its pool.
        This is the back-off between attempts: `_resolve_lock_holders`
        calls it after an unsuccessful probe so that a waiting lock
        stops being counted as a subscriber, and the next attempt
        subscribes from scratch, on a fresh subscription client but the
        same command connection.

        In a forked child (see `_in_subscribing_process`) all of that
        shrinks to dropping the references: the thread does not exist
        in the child, and every socket in sight is the parent's live
        subscription, which the child may not touch.

        The teardown is exception safe. `thread` and `pubsub` are
        cleared before their cleanup steps run, every step runs even
        when an earlier one fails, and only the first failure is
        re-raised once the rest has run (see `_keep_first_error`). One
        failed unsubscribe therefore cannot leave a stale `pubsub`
        behind that would trip the ``assert not self.pubsub`` guard on
        every later `acquire`.

        The unsubscribe is skipped when the pubsub no longer owns a
        connection. The worker thread closes the pubsub itself when it
        is stopped (redis-py's ``PubSubWorkerThread.run`` behaviour), so
        in the normal release path the subscription is already gone by
        the time this method looks at it. Unsubscribing then would check
        a fresh connection out of the pool and reconnect purely to
        unsubscribe from a subscription the server already discarded.
        Only a pubsub that still owns a connection - the
        `_start_subscription` rollback path, where the thread never
        ran - has anything left to unsubscribe.

        A thread is only joined when its `start` succeeded. A thread
        whose `start` raised has no ``ident`` yet, and joining it would
        raise ``RuntimeError`` instead of the error that actually broke
        the acquire. ``is_alive`` would be the wrong test: a thread that
        already finished is no longer alive but can still be joined.

        The join is also skipped when this method runs *on* the worker
        thread itself, because joining the current thread raises
        ``RuntimeError`` too. That is a supported path, not an anomaly:
        an ``on_lost`` callback calling `release` executes on the
        worker thread, and the worker is already stopping by then, so
        skipping the join only means the thread finishes on its own a
        moment after the release returns.

        Keeping the connection alive here is not an optimisation but a
        correctness requirement. `channel_handler` answers pings over
        `connection` from the worker thread, and `acquire` keeps working
        with the connection it fetched before its retry loop. Closing
        and clearing the connection between attempts is exactly the bug
        that used to interrupt the whole process: the next attempt
        resubscribed on the stale reference while ``self.connection``
        was `None`, the handler's assert fired on the worker thread, and
        `PubSubWorkerThread.run` escalated it to the main thread.

        Raises:
            Exception: The first error any teardown step raised,
                re-raised after the remaining steps have run.
        """
        first_error: Exception | None = None
        same_process: bool = self._in_subscribing_process()
        self._subscription_pid = None

        thread: PubSubWorkerThread | None = self.thread
        self.thread = None
        # In a forked child the thread object is a ghost: fork clones
        # only the calling thread, and joining a thread that never ran
        # in this process can hang on its inherited internal lock.
        if thread is not None and same_process:
            try:
                thread.stop()
                if (
                    thread.ident is not None
                    and thread is not threading.current_thread()
                ):
                    thread.join()
                    time.sleep(0.01)
            except Exception as error:
                first_error = _keep_first_error(first_error, error)

        pubsub: redis.client.PubSub | None = self.pubsub
        self.pubsub = None
        if pubsub is not None and same_process:
            try:
                # redis-py does not annotate `PubSub.connection` (the
                # constructor assigns a plain `None`), so mypy infers the
                # attribute as always-`None` and basedpyright sees an
                # unknown. The cast gives both the real optional type.
                pubsub_connection: object | None = typing.cast(
                    'object | None',
                    pubsub.connection,
                )
                if pubsub_connection is not None:
                    # `PubSub.unsubscribe()` is unannotated in redis-py
                    pubsub.unsubscribe(  # type: ignore[no-untyped-call]
                        self.channel,
                    )
            except Exception as error:
                first_error = _keep_first_error(first_error, error)
            try:
                pubsub.close()
            except Exception as error:
                first_error = _keep_first_error(first_error, error)

        first_error = self._close_subscription_client(
            first_error,
            teardown=same_process,
        )

        if first_error is not None:
            raise first_error

    def _close_subscription_client(
        self,
        first_error: Exception | None,
        teardown: bool = True,
    ) -> Exception | None:
        """Close the dedicated subscription client and its pool.

        The client is per attempt and always owned by this lock, also
        when it came from `subscription_connection_factory`, so it goes
        down with the subscription. Its pool is disconnected explicitly
        because ``Redis.close`` leaves an externally supplied pool
        alone, and the pubsub connection was checked out of exactly
        that pool. Follows the same exception-safe teardown discipline
        as the rest of `_unsubscribe`: the reference is cleared first,
        both steps always run, failures are folded through
        `_keep_first_error`.

        Args:
            first_error: The error the surrounding teardown kept so
                far, or `None`.
            teardown: Whether the client's sockets may be touched at
                all. `_unsubscribe` passes False in a forked child,
                where the reference is dropped but the connections
                belong to the parent.

        Returns:
            The error the caller should keep: `first_error` when it was
            already set, otherwise the first failure raised here, or
            `None` when everything succeeded.
        """
        subscription_client: redis.client.Redis | None = (
            self._subscription_client
        )
        self._subscription_client = None
        if subscription_client is not None and teardown:
            try:
                subscription_client.close()
            except Exception as error:
                first_error = _keep_first_error(first_error, error)
            try:
                subscription_client.connection_pool.disconnect()
            except Exception as error:
                first_error = _keep_first_error(first_error, error)
        return first_error

    def release(self) -> None:
        """Give up the lock and undo everything `acquire` set up.

        Stops and joins the keep-alive thread, closes the pubsub (see
        `_unsubscribe`), and forgets any election this lock had won. A
        connection the lock created itself is closed and cleared, so the
        next `get_connection` builds a fresh one. A connection supplied
        by the caller is left alone.

        Dropping the subscription is not merely cleanup, it *is* the
        release: other processes learn the lock is free by no longer
        seeing this subscriber, with no key to delete and no expiry to
        wait for.

        The teardown is exception safe: every step runs even when an
        earlier one fails, `thread`, `pubsub` and a self-created
        `connection` are cleared regardless, and only the first failure
        is re-raised once everything has run (see `_keep_first_error`).
        A release interrupted by a dead Redis therefore still leaves the
        instance ready for a later `acquire` instead of permanently
        tripping its ``assert not self.pubsub`` guard.

        This is the terminal teardown. The back-off between attempts is
        `_unsubscribe`, which keeps the connection so the retry loop and
        the ping handler can keep using it; this method is for when the
        lock is done, either released by the caller or giving up with
        `AlreadyLocked`. `_try_subscribe` also calls it when a
        subscription failure is about to propagate out of `acquire`,
        which is terminal too.

        Calling this when nothing was acquired is harmless - it still
        closes a self-created connection if one exists - which is what
        makes both that rollback and `__del__` safe.

        In a forked child every socket in sight belongs to the parent,
        so the teardown only drops this process's references (see
        `_in_subscribing_process`): the parent keeps its lock, and the
        child's `release` (or garbage collection) cannot silently
        revoke it. The child must not otherwise use an inherited lock
        instance; it should build its own.

        A loss is *not* erased here: releasing a lock that was revoked
        while held leaves `lost` True (and the causal error in place)
        until the next `acquire`, so the loss stays observable after
        the teardown - the ``with`` block exit and code checking `lost`
        after a bare `release` both rely on that. Releasing never
        raises on account of a loss; only genuine teardown failures
        propagate.

        Raises:
            Exception: The first error any teardown step raised,
                re-raised after the remaining steps have run.
        """
        first_error: Exception | None = None
        # Snapshot before _unsubscribe clears the recorded pid: the
        # command connection was created alongside the subscription, so
        # the same fork test governs whether closing it is safe.
        same_process: bool = self._in_subscribing_process()
        with self._mode_lock:
            self.writer_elected = False
        with self._state_lock:
            if self._lock_state is not _LockState.LOST:
                self._lock_state = _LockState.IDLE
                self._lost_error = None
        try:
            self._unsubscribe()
        except Exception as error:
            first_error = error
        if same_process:
            first_error = self._close_response_client(first_error)
        else:
            with self._state_lock:
                _register_response_client(self, None)

        # Only close connections we created ourselves; caller-supplied ones
        # are left untouched. Clear it even when closing fails so a later
        # acquire recreates the connection instead of reusing a broken one.
        # A forked child clears without closing: the sockets are the
        # parent's.
        if self.close_connection and self.connection is not None:
            connection: redis.client.Redis = self.connection
            self.connection = None
            if same_process:
                try:
                    connection.close()
                except Exception as error:
                    first_error = _keep_first_error(first_error, error)

        if first_error is not None:
            raise first_error

    def __del__(self) -> None:
        """Release the lock when the object is garbage collected.

        A safety net for a lock that was never released explicitly, not a
        substitute for `release` or a ``with`` block. CPython's reference
        counting usually runs this promptly, but PyPy collects whenever
        it sees fit, and nothing runs at all if the interpreter exits
        while a reference is still alive.

        That last case is harmless here, which is the advantage of
        holding a lock in a connection rather than in a key: the process
        exits, the daemon reader thread goes with it, the socket closes
        and Redis releases the lock.

        Every error is suppressed here, deliberately. A
        finalizer often runs during interpreter shutdown, where even the
        import a reconnect attempt triggers can fail (``ImportError:
        sys.meta_path is None``), and raising from here only produces an
        "Exception ignored in" message that the code dropping the
        reference can never catch.
        """
        with contextlib.suppress(Exception):
            self.release()
