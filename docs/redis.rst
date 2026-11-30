Redis Lock
==========

`RedisLock` coordinates processes across machines through a Redis pubsub
channel. See :doc:`lock-types` for where it
fits next to the file-based locks, and :doc:`quickstart` for installing
portalocker itself. This page is the deep dive: why the lock works this
way, installing the extra it needs, everyday usage, who owns the
underlying connection, how a holder learns that it lost the lock, the
two opt-in hardenings on top of that (an end-to-end self-check and
fencing tokens), how a wedged holder gets cleaned up, and how to
exercise all of it with `fakeredis` instead of a real server.

Why a pubsub lock
------------------

The common way to build a Redis lock is a key with a time to live: the
holder writes ``SET <name> <token> NX PX <ttl>`` and keeps refreshing it
for as long as it needs the lock. That design has one persistent problem.
When the holder crashes or stops refreshing the key, every other contender
waits out the remaining TTL. A lost connection does not establish whether
the holder has stopped running. Shortening the TTL narrows
that window but trades it for a different failure: a holder that is
merely slow, not dead, can lose a lock it still believes it owns.

`RedisLock` keeps the lock in a *subscription* instead of a key. A holder
subscribes to the lock channel, and a background thread keeps reading
from it, so ownership is a property of a live connection rather than a
stored value. Redis releases ownership when it removes the subscription,
without waiting for a key to expire. A clean release normally closes the
connection promptly, but a crash or network partition can take time to
detect. Since 4.2.0 the holder records loss when its subscription worker
detects the failure (see `Losing a lock`_). Redis and the holder can observe
the failure at different times. There is no lease to refresh, though
connection health checks and optional self-checks still generate traffic.
Each acquisition attempt asks the channel who is currently there.

That ask is a ping/pong published on the channel itself: a probing lock
publishes a ping carrying a private response channel, and every
subscriber answers with its holder id and current mode. Shared readers
hold the lock together. An exclusive writer holds it alone. Competing
writers agree on a single winner by sorting the pending holder ids they
all observed, with no coordinator and no message exchange beyond that one
probe.

Since 4.2.0 every reply also carries an ``elected`` boolean, so a writer
that has already won the election stays visible while it waits for the
readers to drain: later writers defer to an advertised incumbent instead
of rerunning the sort against it, which used to let a lower-id newcomer
usurp a waiting writer. Because a reply is a snapshot that can predate
the election it should have reported, the incumbent also waits one extra
probe round rather than promote while a lower-id newcomer that has not
yet advertised seeing the election is still on the channel. The field is
optional on the wire and the record keeps protocol version 1, so
portalocker 4.0 and 4.1 holders parse it unchanged, simply ignore the
field, and keep the old id election on mixed channels. Full incumbency
protection holds once every writer on a channel runs 4.2 or later, with
handover delayed by that one probe round when a newcomer's reply raced
the incumbent's election.

Releases after 4.4.2 add one more optional key, ``nonce``. The ping a
holder publishes to check itself carries a random one, both for a
self-check (see `Self-checking a held lock`_) and for the confirm that
follows a fencing token (see `Fencing tokens`_), and the built-in reply
to such a ping repeats it. An ordinary probe ping carries none. The
record keeps protocol version 1 here too: a 4.4.2 holder ignores the key
in a ping and sends a reply without it, and a reply without it is a
valid reply. A ping contains the lock's channel name, so a frame is only
read up to 4096 characters plus the length of that name as JSON escapes
it, and anything longer is dropped as somebody else's traffic.

A promotion is also verified after the fact. A reply is a snapshot, so
a probe can miss a peer's promotion by milliseconds - most easily the
uncontended fast path, which promotes on a bare subscriber count
without probing at all - and two writers could then promote on each
other's stale replies. Since 4.2.0 every promoted writer runs one
confirm probe while its new exclusive record is already visible on the
wire, so two freshly promoted rivals see each other and resolve the
conflict deterministically: the lower holder id keeps the lock, the
higher id demotes and retries. On an uncontended channel the confirm
is a single extra subscriber count, which keeps the fast path at a few
milliseconds.

Installation
-------------

`RedisLock` needs the ``redis`` package, which is an optional extra:

.. code-block:: console

    pip install "portalocker[redis]"

Without it, ``portalocker.RedisLock`` is a stub class rather than an
import failure: `portalocker/__init__.py` imports `portalocker.redis`
inside a ``try``/``except ImportError``, so the rest of the package
stays usable without the extra. A missing ``redis`` package therefore
only surfaces when something actually tries to *use* `RedisLock` -
constructing the stub raises an ``ImportError`` naming the extra - not
when ``import portalocker`` itself runs. Before 4.2.0 the fallback was
`None`, so constructing it failed with ``TypeError: 'NoneType' object
is not callable`` instead of naming the missing dependency.

Basic usage
------------

Every example on this page runs against `fakeredis` instead of a real
server, the same way `portalocker_tests/test_redis.py` does. See
`Testing against fakeredis`_ at the end of this page.

>>> import fakeredis
>>> import portalocker
>>> connection = fakeredis.FakeStrictRedis(
...     server=fakeredis.FakeServer(), decode_responses=True
... )
>>> with portalocker.RedisLock('some_channel', connection=connection):
...     print('do something here')
do something here

`RedisLock` is exclusive by default. Pass
``flags=portalocker.LockFlags.SHARED`` for a reader that can coexist with
other readers, while an exclusive writer waits for every shared reader to
release first:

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

``health_check_interval`` enables periodic connection checks. It is part
of `RedisLock.DEFAULT_REDIS_KWARGS` and defaults to ``10`` seconds unless
you supply a connection directly, in which case that connection's settings
apply. This interval alone does not bound network failure detection.
See `Self-checking a held lock`_ for an application-level deadline.

Connection handling
---------------------

`RedisLock` either uses a connection handed to it, or builds its own:

>>> given = portalocker.RedisLock('given_channel', connection=connection)
>>> given.connection is connection
True
>>> standalone = portalocker.RedisLock('standalone_channel')
>>> standalone.connection is None
True

The distinction matters for cleanup, and it is visible on the instance:
a connection passed to the constructor is never closed by the lock, since
the caller owns it and is expected to manage it. A connection `RedisLock`
builds for itself is owned by the lock instead: it is created lazily, on
first use, from ``redis_kwargs`` (with `RedisLock.DEFAULT_REDIS_KWARGS`
filled in for anything not overridden), and `RedisLock.release` closes and
clears it, so the following `RedisLock.acquire` builds a fresh connection
rather than reusing a closed one. Against a real server that looks like:

.. code-block:: python

    import portalocker

    lock = portalocker.RedisLock(
        'some_channel',
        redis_kwargs={'host': 'redis.internal', 'port': 6379},
    )
    lock.connection is None  # True: nothing has connected yet
    with lock:
        lock.connection is not None  # True: created on first use
    lock.connection is None  # True: release() closed and cleared it

Since 4.2.0 the connection above is only the *command* connection
(probes, pings, ``CLIENT LIST``). The subscription that actually holds
the lock lives on a dedicated client the lock builds for every
attempt, derived from the command connection's pool but configured to
never retry and never reconnect, with the holder's name set at the
connection level. See `Losing a lock`_ for why. Exotic setups whose
pools the derivation cannot clone (Sentinel, cluster, custom pool
classes) pass ``subscription_connection_factory`` to build that client
themselves.

The replies to a probe and to a self-check ping are read on a second
private client, built once per lock from the command connection's pool
and closed by ``release``. It decodes with
``encoding_errors='replace'``, so a reply that is not UTF-8 is dropped
instead of breaking the read. In 4.4.2 those replies were read through
``connection.pubsub()`` of the connection you supplied, which the lock
no longer calls for them: a wrapper that counts or replaces ``pubsub()``
does not see the response subscriptions, and a bare ``MagicMock()``
connection with a scripted ``pubsub()`` no longer answers
`RedisLock.probe`, while ``MagicMock(spec=redis.Redis)`` still does.
A connection whose pool cannot be cloned falls back to the 4.4.2
behaviour and reads the replies on the command connection itself.

The same lifecycle is observable end to end without a real server, by
pointing the connection `RedisLock` would normally build at a `fakeredis`
server instead of a real one:

>>> import redis
>>> pool = redis.ConnectionPool(
...     connection_class=fakeredis.FakeConnection,
...     server=fakeredis.FakeServer(),
...     decode_responses=True,
... )
>>> built = portalocker.RedisLock(
...     'built_channel', redis_kwargs={'connection_pool': pool}
... )
>>> built.connection is None
True
>>> with built:
...     built.connection is not None
True
>>> built.connection is None
True

Losing a lock
---------------

Redis removes a lock's ownership when it removes the subscription. The
holder detects loss separately, when its subscription worker sees a
connection error or a failed self-check. Detection can be delayed by a
network partition. Since 4.2.0 the subscription lives
on a dedicated connection with a zero-retry, zero-reconnect policy: a
transparently resurrected subscription would be a silent re-acquisition
of a lock the holder may have lost to someone else in the gap, so the
first read error after a revocation is terminal, and the keep-alive
thread turns it into a loss the application can observe on four
channels:

- `RedisLock.lost` turns `True` and stays `True` through
  `RedisLock.release`, until the next `RedisLock.acquire` resets the
  instance.
- `RedisLock.ensure_held` raises
  :class:`~portalocker.exceptions.LockLostError` (carrying the channel,
  the holder id and the causal error as ``__cause__``). Long critical
  sections can call it periodically to stop after an observed loss.
  It checks the local recorded state and does not make a fresh request
  to Redis or detect an unobserved partition.
- A ``with`` block whose body finishes cleanly raises
  :class:`~portalocker.exceptions.LockLostError` on exit, after
  releasing. A body exception is never masked by it.
- An ``on_lost`` callback passed to the constructor fires exactly once
  per loss, on the keep-alive thread. Keep it short, do not take
  application locks inside it, and expect anything it raises to be
  logged rather than propagated. Calling ``release()`` on the lost
  lock inside the callback is fine: the teardown skips joining the
  worker thread it runs on, and that thread exits on its own right
  after the callback returns.

By default a loss additionally interrupts the main thread with a
`KeyboardInterrupt`, which is the historical behaviour and every bit as
best-effort as it sounds: a custom ``SIGINT`` disposition, a main
thread blocked in a C call, or a broad ``except`` all swallow it.
portalocker 5.0.0 flips the ``interrupt_on_lost`` default to `False`,
and until then a loss under the implicit default emits a
`DeprecationWarning` at the moment it interrupts. Pass
``interrupt_on_lost`` explicitly to choose your side early.

Injecting a read failure into the keep-alive thread stands in for a
killed connection well enough to show the whole surface without a real
server:

>>> import redis.exceptions
>>> lost_locks = []
>>> lock = portalocker.RedisLock(
...     'doomed_channel',
...     connection=connection,
...     on_lost=lost_locks.append,
...     interrupt_on_lost=False,
... )
>>> _ = lock.acquire()
>>> lock.ensure_held()  # held and healthy: returns quietly
>>> def broken_read(*args, **kwargs):
...     raise redis.exceptions.ConnectionError('connection killed')
>>> lock.pubsub.get_message = broken_read
>>> import time
>>> while not lost_locks:  # the worker notices within its sleep interval
...     time.sleep(0.01)
>>> lost_locks == [lock]
True
>>> lock.lost  # recorded before the callback ran, so already true here
True
>>> try:
...     lock.ensure_held()
... except portalocker.LockLostError as error:
...     print(error.channel, type(error.__cause__).__name__)
doomed_channel ConnectionError
>>> lock.release()  # never raises on account of the loss
>>> lock.lost  # still observable after release
True
>>> _ = lock.acquire()  # a fresh acquire resets the instance
>>> lock.lost
False
>>> lock.release()

Connection settings and older holders need care:

- When ``socket_timeout`` is set, a read exceeding it counts as a loss.
  Slow links can produce false loss reports.
- The dedicated subscription connection speaks RESP2, because RESP3
  maintenance notifications drive a reconnect path in redis-py that
  bypasses the retry policy. If you need RESP3 on the subscription,
  supply ``subscription_connection_factory`` and disable maintenance
  notifications yourself. The factory must yield a client whose
  connections do not retry or reconnect, and one that decodes with
  ``encoding_errors='replace'``: with strict decoding, redis-py raises
  inside the worker's read on the first non-UTF-8 frame anybody
  publishes to the channel, and that read error is a loss. The client
  the lock derives itself is configured that way.
- A holder running portalocker 4.1 or older still resubscribes
  silently after a kill, so the loss guarantee covers a channel only
  once every participant on it runs 4.2 or later.
- A half-open connection may deliver neither a TCP reset nor data. Its
  failure can remain undetected until traffic or transport timeouts
  reveal it. With ``health_check_interval=0`` (redis-py's default for a
  connection you supply yourself), there are no periodic health-check
  pings. A nonzero interval creates traffic, but does not itself impose
  a deadline for every kind of partition. Enable the end-to-end check
  from `Self-checking a held lock`_ for an application-level deadline.
- A forked child inherits the lock object and the parent's sockets.
  The child's ``release`` (explicit or via garbage collection) only
  drops the child's local references. The network teardown is skipped
  outside the subscribing process, because an UNSUBSCRIBE over the
  inherited socket would silently revoke the parent's lock. A child
  that needs the lock must build its own instance. The child's copy
  also draws its own ``holder_id`` the moment the fork completes, so a
  forked sibling that does subscribe is a distinct holder on the wire
  instead of passing as the parent.
- A held lock cannot be copied: ``copy.copy`` and ``copy.deepcopy``
  raise ``TypeError`` while a lock is active, because a shallow twin
  shared the subscription and its ``release`` or garbage collection
  revoked the original's lock without a loss signal. An idle lock
  copies into an independent idle lock with its own ``holder_id`` and
  its own thread locks, where 4.4.2 handed the copy the original's
  ``holder_id``. The copy shares a connection you supplied and never
  one the lock created. ``copy.deepcopy`` copies the configuration as
  well, so the twin has its own ``redis_kwargs``, where ``copy.copy``
  shares them with the original.
  Pickling a ``RedisLock`` fails in every state, because its state
  holds thread locks. The error is pickle's own: ``TypeError``, or
  ``pickle.PicklingError`` from protocols 0 and 1 on Python 3.10.
  A subclass that defines its own ``__getstate__`` and ``__setstate__``
  decides for itself what travels. It pickles as it did in 4.4.2, in
  every lock state, and a copy goes through the same two methods, with
  ``copy.deepcopy`` deep-copying the state in between. The refusal
  while active and the new ``holder_id`` apply to such a subclass too.
  A subclass that defines its own ``__reduce__`` or ``__reduce_ex__``
  is pickled and copied through that method and nothing else, held or
  idle, as in 4.4.2: what the method builds is the copy.

After revocation, a new holder can acquire while the old holder still
runs. Observing the loss and stopping application work are separate steps,
and neither happens atomically with a write to your resource. To reject
stale writes, the resource itself must check the optional token described
in `Fencing tokens`_.

Self-checking a held lock
--------------------------

Everything in `Losing a lock`_ rides on the socket: the revocation
becomes a read error, the worker escalates it, done. A half-open link
breaks that chain. When the peer is hard-powered off or the network
partitions without ever delivering a TCP reset, reads see nothing and
error never, so the holder keeps believing it holds a lock the server
may long have handed to someone else - until the kernel gives up on
retransmits, minutes later. The health-check ping only helps once
something writes into the dead socket, and with
``health_check_interval=0`` (redis-py's default for a connection you
supply yourself) nothing ever does.

The opt-in ``self_check_interval`` closes that gap above the
transport. Every interval, a held lock publishes an ordinary liveness
ping to its own channel and requires its own reply back through the
same response-channel machinery every probe uses, within
``min(self_check_interval, unavailable_timeout)`` seconds. Only a
working loop produces that echo - publish, server, subscription,
handler, reply - so a subscription that silently delivers nothing
fails the check within about one interval. A failed check is a loss
like any other: it is classified as a connection loss, with
:class:`~portalocker.redis.RedisLockSelfCheckError` as the
``__cause__`` of the :class:`~portalocker.exceptions.LockLostError`,
and every loss channel from `Losing a lock`_ fires identically.

The ping of a check carries a random ``nonce``. A reply with this
holder's id only counts once the held subscription itself delivered the
ping with that nonce, so a reply another client forges on the response
channel cannot pass the check for a subscription that delivers nothing.
The lock notes the nonce before it calls ``channel_handler``, and the
reply does not have to repeat it, so a subclass that replaces
``channel_handler`` and publishes its own record keeps passing the
check.

Staging the failure without a real network partition means breaking
the delivery path while keeping the socket healthy, which is exactly
what disabling the subscription's handler does:

>>> lock = portalocker.RedisLock(
...     'self_checked_channel',
...     connection=connection,
...     thread_sleep_time=0.01,
...     self_check_interval=0.1,
...     interrupt_on_lost=False,
... )
>>> _ = lock.acquire()
>>> # Frames still arrive and nothing ever errors. Only the missing
>>> # echo can reveal that the holder has gone deaf.
>>> for key in list(lock.pubsub.channels):
...     lock.pubsub.channels[key] = lambda message: None
>>> import time
>>> while not lock.lost:  # detected within about one interval
...     time.sleep(0.01)
>>> try:
...     lock.ensure_held()
... except portalocker.LockLostError as error:
...     print(type(error.__cause__).__name__)
RedisLockSelfCheckError
>>> lock.release()

The check stays honest about its costs, which is why it is opt-in:

- Two extra round trips per interval per holder (one publish, one
  short-lived response subscription), plus one reply from every other
  holder on the channel, since a self-check ping looks like a normal
  probe ping to them.
- It verifies the whole loop, command connection included. A holder
  whose command path is down fails the check even though its
  subscription may be fine - deliberately, because that holder could
  not answer other probers' pings either and would be reaped by the
  next contended probe anyway - but it does mean a command-connection
  outage can cost a hold. Occasional false losses on a struggling
  link are the price of never running blind.
- Left unset (the default), no check ever runs and the lock puts no
  extra traffic on the wire.

Fencing tokens
---------------

Detection has a floor. From the instant a holder is revoked until its
worker observes the loss, the old holder and the new one both run, and
no lock - this one included - can shrink that window below its
detection latency. A resource that must never accept a stale write
therefore needs a check on its own side, and a fencing token is that
check's raw material: a number every exclusive grant increments, so
the resource can remember the highest token it has seen and reject
anything older.

Pass ``fencing=True`` and every exclusive grant runs ``INCR`` on
``<channel>-fence`` (see `RedisLock.fence_key`) right after the grant
is confirmed, exposing the result as `RedisLock.fence_token`:

>>> writer = portalocker.RedisLock(
...     'fenced_channel', connection=connection, fencing=True
... )
>>> rival = portalocker.RedisLock(
...     'fenced_channel', connection=connection, fencing=True
... )
>>> with writer:
...     writer.fence_token
1
>>> with rival:
...     rival.fence_token
2
>>> writer.fence_token  # survives release, until the next acquire
1
>>> connection.get(writer.fence_key)  # release leaves the key behind
'2'

The resource-side check is the half portalocker cannot do for you:
store the token next to every write and refuse tokens smaller than
the largest one already stored. With a SQL store that is one guarded
``UPDATE``:

.. code-block:: python

    with portalocker.RedisLock('jobs', fencing=True) as lock:
        cursor.execute(
            'UPDATE jobs SET state = %s, fence = %s'
            ' WHERE id = %s AND fence <= %s',
            (state, lock.fence_token, job_id, lock.fence_token),
        )
        if cursor.rowcount == 0:
            raise RuntimeError('stale fence token: a newer holder won')

A stale holder still running inside the detection window carries a
smaller token, so its write matches zero rows instead of clobbering
the newer holder's work. Any storage with a compare-and-set works the
same way, and a resource that cannot check anything gains nothing
from fencing, which is the honest limit of the whole technique.

What the flag signs you up for, stated plainly:

- The counter key never expires, by design: monotonicity must survive
  idle periods, so ``release`` leaves ``<channel>-fence`` behind and
  nothing in portalocker ever deletes it. One small key per fenced
  channel is the storage bill, and this is the one deliberate
  exception to the module's nothing-is-stored design. Delete the key
  by hand only when no resource remembers a token from it any more.
- Only fencing-enabled writers bump the counter. A portalocker 4.1
  holder, or a 4.2+ writer constructed without ``fencing=True``,
  takes the channel without drawing a token, so the tokens order
  exactly the exclusive grants of fencing-enabled writers and say
  nothing about anyone else. Enable it on every writer of a channel,
  or the guarantee quietly narrows to the writers that opted in.
- Shared holders never carry a token: `RedisLock.fence_token` stays
  `None` for readers, ``fencing=True`` or not, because coexisting
  grants have no single-writer order for a token to express. Fencing
  is a writer-side guarantee.
- A failed ``INCR`` fails the acquire. Transient connection trouble
  costs one attempt like any other blip, while a fence key of the
  wrong type raises immediately instead of burning the timeout. With
  fencing enabled the lock is never reported held without a token.
- A token is only kept when the subscription outlived the ``INCR``.
  The ``INCR`` runs on the command connection and says nothing about
  the subscription that is the lock, so right after it the writer
  publishes a liveness ping on that same connection and requires its
  own echo back through the held subscription within
  ``unavailable_timeout``. Redis runs one connection's commands in
  order, so the echo proves the subscription existed when the token
  was drawn, and a holder whose subscription died in the window
  between the confirm probe and the ``INCR`` abandons the attempt
  instead of out-tokening the writer that replaced it. One ping round
  trip per fenced exclusive grant is the cost.
- Every fencing writer on a channel must use the same logical Redis
  database. Pub/sub is database-agnostic, so the channel (and the
  lock) is shared across ``db`` numbers, while the counter key lives
  in the database the command connection selected: writers on
  different databases would share the lock but not the token order.

Crashed holders
-----------------

When Redis observes a closed connection it removes the subscription, so
no reaping is needed for that holder. A crash or network partition may
not close the connection promptly from Redis's point of view. A subscriber
Redis still *counts* can also stop answering probes, which would leave the
channel permanently inconsistent, since the subscriber count would never
again match the number of holders willing to answer a probe.

During a normal, contended `RedisLock.acquire`, that reaping is automatic
and internal. When a probe collects fewer holder replies than there are
counted subscribers, portalocker matches every ``CLIENT LIST`` entry
against the holder ids that did answer, kills (``CLIENT KILL``) any
connection that is named like a holder of this channel but is not among
them, and reports the probe as inconclusive so the caller retries against
the now-cleaned-up channel. Because ownership lives in the connection,
killing it is what releases that holder's lock.

For a standalone look at a channel, `RedisLock.probe` publishes the
same liveness ping a real acquisition would and returns one
`RedisLockHolder` per subscriber, without killing anything, without
leaving a subscription behind, and without touching the lock's own
state. An unanswered probe raises rather than reporting the channel as
free, because "nobody answered" and "nobody is there" are different
statements and confusing them is how double locks happen:

>>> holder = portalocker.RedisLock('liveness_channel', connection=connection)
>>> _ = holder.acquire()
>>> prober = portalocker.RedisLock('liveness_channel', connection=connection)
>>> [h.mode.value for h in prober.probe()]
['exclusive']
>>> holder.release()
>>> prober.probe()
[]

`RedisLock.check_or_kill_lock`, the liveness check from before 4.0.0,
is deprecated since 4.2.0 and will be removed in 5.0.0: its reap arm
kills connections based on a caller-chosen timeout with none of the
protocol discipline that protects live-but-slow holders inside
`RedisLock.acquire`, and since 4.0.0 it can only match this instance's
own connection name anyway. Use `RedisLock.probe` for the read-only
question and leave the reaping to `RedisLock.acquire`.

`fakeredis` does not implement ``CLIENT KILL``, so the reaping inside
`RedisLock.acquire` is only exercised against a live server in
`portalocker_tests/test_redis.py`. Against `fakeredis`, the internal
cleanup helper is monkeypatched to a no-op so the rest of the contention
logic can still be tested without it.

Reaping only reaches subscribers that are named like holders. Any Redis
client can ``SUBSCRIBE`` to the lock channel without ever answering a
ping, and such a subscriber is counted by ``PUBSUB NUMSUB`` while no
``CLIENT LIST`` entry can be attributed to it, so every exclusive
acquire on that channel stays inconclusive until the subscriber leaves.
The lock cannot repair that; it logs a warning once per acquire naming
the channel and the number of unidentified subscribers, and the acquire
ends in ``AlreadyLocked`` when its timeout runs out. Likewise, a client
that publishes forged records on the response channels makes every
probe inconclusive (a reply set with more distinct ids than counted
subscribers, or two different records for one id, is never acted on).
The fix is on the server: reserve the lock channel and its
``<channel>-*`` response channels for portalocker clients with Redis ACL
channel permissions, and treat anybody who may publish on them as a
lock participant.

Testing against fakeredis
----------------------------

Every example on this page uses `fakeredis` in place of a real Redis
server, matching `portalocker_tests/test_redis.py`:

>>> connection = fakeredis.FakeStrictRedis(
...     server=fakeredis.FakeServer(), decode_responses=True
... )
>>> lock = portalocker.RedisLock('test_channel', connection=connection)

A single ``FakeServer`` stands in for a real Redis instance, and separate
``FakeStrictRedis`` connections attached to the *same* server behave like
separate processes talking to the same server, which is what makes
contention testable without a network:

>>> server = fakeredis.FakeServer()
>>> conn_a = fakeredis.FakeStrictRedis(server=server, decode_responses=True)
>>> conn_b = fakeredis.FakeStrictRedis(server=server, decode_responses=True)
>>> first = portalocker.RedisLock('contended_channel', connection=conn_a)
>>> second = portalocker.RedisLock(
...     'contended_channel', connection=conn_b, fail_when_locked=True
... )
>>> _ = first.acquire()
>>> try:
...     second.acquire()
... except portalocker.AlreadyLocked:
...     print('contended, as expected')
contended, as expected
>>> first.release()

`portalocker_tests/test_redis.py` runs its suite against `fakeredis`
always, and against a live server too whenever one is reachable, through a
fixture that hands out a fresh connection *factory* rather than one shared
connection, so each test gets independent connections the way the
examples above do. The one gap `fakeredis` leaves is ``CLIENT KILL``, as
noted in `Crashed holders`_ above: tests that depend on it either run
against a live server only, or monkeypatch the reaping helper to a no-op
so the rest of a contention scenario is still covered without it.
