4.5.0:

 * The default ``directory`` of ``BoundedSemaphore`` and
   ``NamedBoundedSemaphore`` is now a private per-user directory under
   the system temporary directory (``portalocker-<uid>``, mode ``0700``,
   on POSIX), created on the first acquire and refused when another user
   owns it or a symlink sits at its path. The slot names are
   predictable, so the shared temporary directory let any local user
   create or lock them in advance. A process on 4.4.2 and one on this
   release no longer share default-directory slots: pass both the same
   explicit ``directory`` during a mixed upgrade. Windows keeps the
   per-user temporary directory. Found by a security audit.
 * What code that relied on the old default directory can notice: the
   directory does not exist until the first acquire, so code that opens
   the paths from ``get_filenames()`` itself gets ``FileNotFoundError``
   before that. An existing ``portalocker-<uid>`` directory of the same
   user is tightened to mode ``0700`` and keeps its files. The default
   follows ``tempfile.gettempdir()`` when the semaphore is constructed
   instead of when ``portalocker`` is imported, and ``directory=None``
   selects it, where 4.4.2 raised ``TypeError`` at acquire. Any other
   ``directory``, passed to the constructor or assigned afterwards, is
   used as it is, as on 4.4.2. Only a semaphore that is handed
   ``<tmp>/portalocker-<uid>`` itself, as the string the library
   computes, gets the treatment of the default. Another spelling of that
   path (a ``pathlib.Path``, a trailing slash, the real path behind a
   symlinked temporary directory) is an ordinary directory and has to
   exist, which it does after the first acquire of any semaphore on the
   default.
 * ``PidFileLock`` writes its PID through a random, exclusively created
   ``.portalocker.<hex>.tmp`` file instead of the predictable
   ``<filename>.<pid>.tmp``. ``read_pid`` reads at most 64 bytes and
   only from a regular file, so a FIFO or device at the pid path reads
   as ``None`` instead of blocking, and so does a pid file longer than
   64 bytes. A symlink at the pid path is still followed. The temporary
   name is 32 bytes long whatever the pid file is called, so a pid file
   with a short name in a directory within 34 bytes of the path limit no
   longer fits, and a name of 246 to 250 bytes now does. This fixes
   `GHSA-w39r-ch5m-2r69
   <https://github.com/wolph/portalocker/security/advisories/GHSA-w39r-ch5m-2r69>`__,
   in which a local user could plant a symlink at
   the predictable temporary name and have the pid write truncate or
   overwrite the file it points to, on 4.0.0 up to 4.4.2. Reported by
   Remi Testa.
 * ``open_atomic`` publishes the inode it wrote, refuses with
   ``OSError(ESTALE)`` when its temporary name was swapped underneath
   it, and never leaves a swapped destination in place. The body has to
   write through the handle or to the temporary file in place: a body
   that replaces ``fh.name`` itself (``os.replace``, ``shutil.move``, a
   tool that saves by rename) is refused with the same error, where
   4.4.2 published the replacement. The file is synchronised through
   the descriptor it was written on instead of reopened by name, so a
   body that closes the handle and then makes the file unreadable is
   published, where 4.4.2 raised ``PermissionError``.
 * ``open_atomic`` refuses a destination that is a symlink it cannot
   resolve (dangling, a loop, or behind a directory it may not search)
   on entry, before the body runs, instead of running the body and
   leaving one temporary file behind per attempt. The
   ``FileExistsError`` names the destination in ``filename``, where the
   publication named the temporary file there and the destination in
   ``filename2``.
 * An ``acquire`` interrupted between taking the operating system lock
   and recording the handle rolls the lock back instead of stranding it.
   ``RLock`` counts an acquire in the step that records the handle, so a
   subclass that calls ``Lock.acquire`` itself and then increments the
   private ``_acquire_count`` counts twice and keeps the lock after its
   ``with`` block.
 * The version fallback that reads ``pyproject.toml`` from a source
   checkout is bounded to 64 KiB, never blocks on a FIFO and accepts
   only a ``[project]`` table named ``portalocker``. It reads the file
   line by line instead of through ``Path.read_text``, and a form feed
   or a Unicode line separator (U+0085, U+2028, U+2029) inside a comment
   or a string counts as the end of a line, so a file with one of those
   in front of the version can read as ``0.0.0``. ``python -m
   portalocker combine`` bakes the version into the combined file.
 * ``RedisLock`` ignores hostile pubsub frames (non-UTF-8, deeply
   nested, or longer than 4096 characters plus the lock's own
   JSON-escaped channel name, counted in bytes on a connection that
   does not decode responses) instead of losing every holder to one,
   treats forged or conflicting probe replies as inconclusive, confirms
   a fenced grant through its own subscription, warns once per acquire
   about a silent foreign subscriber, refuses to copy while held
   (unless a subclass copies through its own ``__reduce__`` or
   ``__reduce_ex__``) and gives a forked child its own ``holder_id``.
   Probe and self-check replies are read on a client that decodes with
   replacement, so one hostile byte on a response channel no longer
   reaps a healthy holder.
   A probe counts every reply it cannot parse (no UTF-8, deeply
   nested, or over the bound) as one exclusive holder named
   ``legacy-<n>``. 4.4.2 did so for a frame that arrived before the
   holder's reply, unless it raised ``UnicodeDecodeError`` or
   ``RecursionError`` out of ``probe``, and a frame that is already
   buffered after that reply is counted now as well, because the probe
   empties the buffer. Once every expected reply is in, the probe waits
   for nothing more, as on 4.4.2, so a surplus or hostile reply that is
   still on its way is not seen. That includes a forged record that
   arrives first and fills the count while the real reply is still a few
   milliseconds away: as on 4.4.2, the probe decides on the forged one.
   A probe whose first reply is such a
   frame does not list the real holder, which 4.4.2 did not either.
   A client that can publish on the server can still get a forged reply
   in ahead of the real one now and then, so the forged-reply checks
   narrow that attack and do not close it.
 * What code built on ``RedisLock`` can notice: ``copy.copy`` and
   ``copy.deepcopy`` of an idle lock return an independent lock with its
   own ``holder_id``, where 4.4.2 gave a shallow copy the original's
   ``holder_id`` and raised ``TypeError`` from ``deepcopy``. A deep copy
   copies the configuration with it, callables such as ``on_lost`` that
   are not plain functions included, and shares only a connection the
   caller supplied. The pings of a self-check and of a fenced-grant
   confirm carry a ``nonce`` that the reply repeats, and the protocol
   version stays 1. The callback in ``lock.pubsub.channels[channel]`` is
   a private method that calls ``channel_handler``, so a subclass that
   replaces ``channel_handler`` keeps working. Replies are read on a
   private client derived from the connection pool and kept outside the
   instance dictionary, so a bare ``MagicMock()`` connection with a
   scripted ``pubsub()`` no longer answers ``probe``, while
   ``MagicMock(spec=redis.Redis)`` still does, and ``vars(lock)`` does
   not contain that client. ``RedisLock`` has no attribute for the
   client either, so a subclass that keeps something of its own in an
   attribute named ``_response_client`` finds it untouched. A
   contended ``acquire`` takes a few milliseconds longer, because a
   drain pass reads on after the expected replies arrived.
 * What a subclass of ``RedisLock`` can notice in a copy or a pickle:
   a subclass with its own ``__getstate__`` and ``__setstate__`` is
   copied through them and pickles in every lock state as on 4.4.2, but
   a copy of it while held raises ``TypeError`` like the base class. A
   subclass with its own ``__reduce__`` or ``__reduce_ex__`` is copied
   and pickled through that method alone, held or idle, as on 4.4.2.
   Only a hook the class defines counts for a copy: a ``__reduce_ex__``
   assigned on one instance, or on Python 3.10 a ``__getstate__`` that
   only ``__getattr__`` supplies, is still used by ``pickle`` and no
   longer by ``copy.copy`` and ``copy.deepcopy``. A lock unpickled from
   a subclass with state hooks carries the ``holder_id`` of the lock it
   was made from, as on 4.4.2. While that original holds the lock,
   ``probe`` on the unpickled one raises ``LockException`` where 4.4.2
   reported one holder, because a reply that names the prober's own
   ``holder_id`` in another mode counts as conflicting. The same holds
   for a copy of a lock whose class supplies ``holder_id`` through a
   property that stores it under another name: the copy keeps the
   original's ``holder_id``, as on 4.4.2, and ``probe`` on it raises
   ``LockException`` while the original holds. A copy restored from a
   ``__getstate__`` that leaves out the lock's thread locks, in a class
   without ``__setstate__``, could not acquire or release on 4.4.2
   either, and ``probe`` on it now raises ``AttributeError`` as well
   when the channel has a subscriber to ask. A class that has a slot
   in a parent class under the name of one of the lock's per-holder
   attributes, such as ``holder_id``, sets a class attribute of the
   same name, and leaves the name out of its state hooks gets a copy
   with a fresh value for that name in its instance dictionary, where
   4.4.2 left the class attribute to answer. The fork hook reaches a
   lock whose constructor ran, and a copy made by the library's own
   copy code that has both thread locks in its instance dictionary,
   and keeps them in a set. It does not reach a lock that came about
   without the constructor: one unpickled, one copied through a
   subclass's own reduce hook, or one built without the base
   constructor. Nor does it reach a copy of a lock whose class cannot
   be hashed (``__eq__`` without ``__hash__``), a copy that lacks a
   thread lock or keeps one in a slot, or a lock that compares equal
   to one the set already holds, copied or not. Such a lock keeps its
   ``holder_id`` in a forked child, as every lock did on 4.4.2.
 * What code that changes how a ``RedisLock`` answers pings can notice:
   ``channel_handler`` is looked up for every message, so a handler
   assigned to the instance after ``acquire`` takes effect, where 4.4.2
   kept the one it subscribed with. A callback registered directly on
   ``lock.pubsub`` instead of through ``channel_handler`` is invisible
   to the self-check, so with ``self_check_interval`` set such a lock
   reports itself lost. A fenced acquire is confirmed by the lock's own
   reply: a subclass whose ``channel_handler`` raises or never replies
   gets ``AlreadyLocked`` from ``acquire`` on a lock built with
   ``fencing=True``, and one that replies late waits for that reply. The
   wait is bounded by ``unavailable_timeout``. With ``fencing=True`` on
   a process too busy to deliver the reply in that time, a single
   attempt such as ``acquire(timeout=0)`` raises ``AlreadyLocked`` on a
   free channel where 4.4.2 acquired. An ``acquire`` with a timeout
   retries, takes longer, and ends in ``AlreadyLocked`` when every
   attempt misses the reply. The time includes opening the connection
   the reply is read on, in every wait. The first hold on a client also
   builds that connection object inside it, and so does a hold after the
   client's connection arguments changed, a hold that waits next to more
   waits than the client has seen at once, a hold after a client's
   ``BlockingConnectionPool`` was assigned another limit, wait or queue
   class, and every hold of a lock that builds its own connection. The
   thread that called ``acquire`` publishes that reply, once the PUBLISH
   of its ping has returned, through the connection the lock sends its
   commands on: the client's, or the one the lock built. A confirm so
   takes one connection of that pool at a time, and a
   ``ConnectionPool`` with ``max_connections=1`` grants a fenced
   acquire of a free channel and has its connection back when
   ``acquire`` returns, as on 4.4.2. For that one ping
   ``channel_handler`` runs on the thread that called ``acquire``, also
   in a subclass that replaced it, and for every other message on the
   lock's worker thread. It runs at most once for that ping, and not at
   all when the attempt ended between the worker's read of the ping and
   the call. A ping that the worker reads after its confirm has ended
   gets the hook on the worker thread, like any other message. An
   ``Exception`` the hook raises for that ping fails the attempt, and a
   ``KeyboardInterrupt`` or ``SystemExit`` raised there leaves
   ``acquire``. A subclass that replaced the private
   ``_on_worker_exception`` gets that ``Exception`` on the thread that
   called ``acquire``, and what its method raises leaves ``acquire``
   too. The confirm shows that the held subscription delivered the
   ping, not that the worker thread can publish: a lock whose worker
   cannot is granted, as on 4.4.2, and loses the hold at the first ping
   of another client. Both PUBLISH commands run inside the wait and
   ``unavailable_timeout`` interrupts neither: an attempt in which one
   of them returns after the wait fails, also when the reply was
   delivered by then. While either is in flight, the pool of a client
   with ``max_connections=1`` has no connection for the worker thread,
   and a ping of another client that arrives in that moment gets the
   pool's error instead of a reply, which fails the attempt. 4.4.2 had
   no confirm and so no such moment. One ``RedisLock`` object in
   several threads stays unsupported, as the ``acquire`` docstring of
   4.4.2 says, and the confirm adds a case. When a second thread calls
   ``release`` and then ``acquire`` on the object while the first
   thread is inside the confirm of its fenced acquire, the attempt of
   the first ends as abandoned and its teardown removes the
   subscription of the second, with no ``on_lost`` and with ``lost``
   still false, or the first returns as granted with ``fence_token``
   ``None`` and loses the subscription to the teardown of the second.
   An ``Exception`` that the hook raises after the second thread has
   taken the worker thread of the attempt off the lock is logged as a
   warning and is not taken for the loss of the new hold. One that
   finds that worker thread still on the lock can be taken for the
   loss of a hold of the other thread: ``on_lost`` runs, the main
   thread is interrupted unless ``interrupt_on_lost`` is off, and the
   teardown of the failed attempt then removes that hold and leaves
   the object idle with ``lost`` false. Two orders end there. In one,
   two threads raced ``acquire`` on the object and the second was
   granted on the subscription of the first while the hook of the
   first ran. In the other, a ``release`` and a granted ``acquire`` of
   the second thread land between the lock's check of that worker
   thread and its handling of the error, a gap of a few statements
   that a replaced ``_on_worker_exception`` widens by whatever it does
   before it calls the stock one. Use one instance per thread.
   When an error leaves
   ``acquire`` from inside the confirm of a fenced grant,
   ``fence_token`` is ``None`` afterwards: the token that was drawn for
   the grant is the token of no hold. While the confirm waits, the
   property reads that token. A fenced grant or a self-check ignores the
   lock's own reply when it is longer than the frame bound, like any
   other frame. The locks on one client read their replies through one
   extra connection pool, which stays for as long as the client's pool
   does. For a client's ``ConnectionPool`` that pool has a limit of
   65536 connections, whatever the client's ``max_connections`` is and
   whatever the class gives a pool by itself: reply waits do not count
   against the client's limit, and many of them at one moment open more
   connections to the server than that limit allows. It keeps one
   connection object, without a socket, for every reply wait that was
   open at its busiest moment. A reply wait beyond the 65536 gets what
   the pool class raises at its limit. On redis-py 8 that is
   ``MaxConnectionsError``, which comes out of ``probe`` and out of
   every ``acquire`` that has a reply to wait for: an exclusive one with
   fencing, and any one of a channel that has a subscriber. On redis-py
   5 it is a ``ConnectionError``, which ``probe`` raises and ``acquire``
   counts as a failed attempt. A self-check that gets either reports its
   lock lost. The reply pool is an instance of the class of the client's
   pool, and the 65536 is assigned to its ``max_connections`` once it is
   built. A pool class that refuses or ignores the assignment, or that
   counts its connections by itself, keeps the limit of its class in the
   reply pool, and beyond that limit a fenced ``acquire`` of a free
   channel fails where 4.4.2, which had no reply to wait for there,
   acquired. A pool class that takes the number and cannot work with it
   fails reply waits too. One that rejects the number when a connection
   is asked for fails every reply wait with the error it raises for
   that. One that sized itself when it was built and reads the attribute
   afterwards fails the reply waits at one moment beyond the size it
   built, with whatever its code raises there. One that counts every
   connection it ever built and hands none out twice reaches the 65536
   after that many reply waits one after the other, and gets what a wait
   beyond the limit gets. 4.4.2 read the replies on the client's own
   pool, where each of these classes had the limit it was given. For a
   client's ``BlockingConnectionPool`` it has the larger of the client's
   ``max_connections`` and the default of the class, with the client's
   ``timeout`` and ``queue_class`` as they were when it was built. A
   held lock and a lock that has probed keep the pool they read on after
   the client's pool is assigned another limit, wait or queue class, and
   a new lock follows the assignment. With more reply waits at one
   moment than the reply pool of a blocking pool has connections, the
   waits beyond them wait for a connection, and one that gets none
   within the client's ``timeout`` fails: ``probe`` raises
   ``ConnectionError`` and ``acquire`` counts a failed attempt. A
   self-check among them whose own time is used up while it waits
   reports its lock lost once it gets a connection or the client's
   ``timeout`` ends, and not before. 4.4.2 failed more probes and
   self-checks in that situation. It had no reply to wait for in a
   fenced ``acquire`` of a free channel, so one that fails this way
   acquired there. A blocking pool class whose constructor takes these
   limits under other names gets a reply pool with the limits of its
   class. A pool class that waits at its limit without deriving from
   ``BlockingConnectionPool`` is taken for one that raises: its reply
   pool waits as its class does by itself, and in a forked child, where
   redis-py resets a pool, a class that fills a queue from
   ``max_connections`` fills 65536 slots. A ``queue_class`` that hands
   out connections first in, first out builds new connection objects in
   every hold until the reply pool is full. A connection argument or a
   ``queue_class`` that refers back to the client or its pool, as a
   streaming credential provider does on redis-py 8, keeps both pools
   for the life of the process, where 4.4.2 let the client's pool go
   with the client. A connection in the extra pool is open only while a
   probe, a self-check or the confirm of a fenced grant waits for
   replies. A lock that builds its own connection has such a pool of its
   own, until ``release``.
 * The autofix workflow runs on pull requests only with a pinned ruff,
   and the master sync token is available only to jobs in the ``pypi``
   environment.
 * Unheld bounded semaphores can again be passed to spawned worker
   processes. Pickle and copy operations recreate the local thread lock
   while preserving the shared slot configuration. Transferring an
   acquired semaphore raises ``TypeError`` instead of copying ownership
   of its open filehandle. A subclass with its own ``__setstate__``
   gets a twin that makes its thread lock on first use. What subclasses
   can notice: ``copy.copy`` restores the twin through attribute
   assignment, so a ``__setattr__`` of the subclass runs on it, and one
   that refuses the assignment makes the copy fail. A subclass with its
   own ``__getstate__`` and no ``__setstate__`` is not covered by the
   ``TypeError`` for an acquired semaphore: its copy shares the open
   filehandle and can release the original's slot. Reported and fixed
   by Rupayon Haldar in `PR #156
   <https://github.com/wolph/portalocker/pull/156>`__.
 * Private slot attributes declared by semaphore subclasses, including
   inherited private slots, survive pickle and copy operations. Fixed by
   Rupayon Haldar in `PR #158
   <https://github.com/wolph/portalocker/pull/158>`__.
 * ``PubSubWorkerThread.stop`` accepts the ``timeout`` argument that
   redis-py 8.2 added to the method it overrides. It returns without
   waiting for the thread, as before, whatever the value.
 * Two exclusive ``RedisLock`` writers waiting for one channel no
   longer spoil each other's probes until both time out. A writer that
   backs off stays subscribed until its worker thread's poll returns,
   and the ping of the other writer's probe wakes it, so it left inside
   that probe and made it inconclusive. The other writer then backed off
   as well, and so on: with a ``check_interval`` below
   ``thread_sleep_time`` 6 to 10 of 60 runs of two writers on a free
   channel ended with neither holding it after 10 seconds, on 4.4.2 and
   on this release before the fix. A lock whose probe ended short
   because somebody left now probes again at once, still subscribed, up
   to three times per attempt and only while its timeout allows, and
   backs off as before when that does not settle it. It never waits out
   a ``check_interval`` on the channel unelected, so its pending record
   does not keep newcomers out. ``acquire(timeout=0)`` still makes one
   probe. The confirm of a promotion probes again at once after such a
   probe as well. A probe run again always pings, even on a count of
   one, and counts only when the lock's own reply is among the answers:
   the one that left can be the lock's own subscription, dropped by the
   server while ``acquire`` ran, and a count of one is then the rival.
   A count of zero in the confirm no longer confirms at all, since the
   lock is subscribed while it confirms and zero proves its own
   subscription is gone. Measured the same way, 0 of 60 runs failed.

4.4.2:

 * The build backend requirement is now ``uv_build>=0.11,<1`` instead of
   ``<0.13``. Every uv minor so far shipped without a change to the
   ``uv_build`` configuration, and the old bound only stopped other build
   frontends and distribution packagers, Fedora with uv 0.13 among them,
   from building the sdist. No library code changed for this. Reported
   and originally patched by Jeremy Cline.

4.4.1:

 * ``open_atomic`` now anchors a relative destination when the context is
   entered, so a working-directory change inside the body no longer makes
   publication raise ``FileNotFoundError`` or leaves the temporary file
   behind after a failing body. As a consequence the ``name`` of the
   yielded handle and the paths in its ``FileExistsError`` messages are
   now absolute. Reported and fixed by Luochenchen.
 * Refreshed the pinned revisions of the CI actions, ``setup-uv`` and
   ``codeql-action`` among them. No library code changed for this.

4.4.0:

 * Deprecated passing a bool as ``timeout`` or ``check_interval``.
   ``bool`` subclasses ``int``, so ``Lock(timeout=True)`` has always
   meant one second and ``timeout=False`` zero, rather than anything the
   caller intended. The value is still honoured and now warns, and it
   raises ``TypeError`` in 5.0. Reported and originally patched by Jon
   Bailey.
 * Pull requests no longer fail on lint findings ruff can fix by itself.
   CI applies those fixes and the autofix.ci app commits them to the
   branch, forks included, so the build only stops for findings that
   need a decision, such as whether a ``pytest.raises`` pattern was
   meant as a regular expression. No library code changed for this.

4.3.2:

 * Restored the coverage badge. CI now merges the coverage data from
   every matrix cell, holds the merged result to the same 100% threshold
   each cell already enforces, and uploads it to Coveralls, so the badge
   measures a build instead of repeating a fixed claim. This release
   carries that README to PyPI. No library code changed.
 * Refreshed the pinned revisions of the CI actions, ``setup-uv`` across
   a major version among them.

4.3.1:

 * Refreshed the README in Markdown and added a branded documentation
   landing page, light and dark logos, and links to the locking guides.
   README examples now run directly from their Markdown source in tests.
 * Corrected the Linux mandatory-locking advice and clarified that Redis
   subscription removal and local loss detection can happen at different
   times during a network failure.
 * Capped Redis retry sleeps at the acquisition deadline. A large
   ``check_interval`` no longer adds a full interval after the timeout.
   Reply polling retains its final read so buffered holder responses are
   processed before deciding that a holder is unavailable.
 * Fixed cancelled Redis acquisition leaving a subscription or elected
   writer behind. Cancellation during setup or between attempts now
   releases resources, preserves the original exception and permits reuse.
 * Updated the single-file bundler for the Markdown README. Source
   distributions now include the supporting files needed by their tests.
 * Added workflow security analysis and isolated wheel/sdist installation
   checks before publication. Actions are pinned to reviewed revisions,
   job permissions are explicit, and live Redis CI checks fail when the
   required server is unavailable.

4.3.0:

 * The filehandle returned by ``Lock`` and ``RLock`` is now typed by the
   open mode (#97): a literal text mode yields ``IO[str]``, a literal
   binary mode ``IO[bytes]``, so ``fh.read()`` type-checks as ``str`` or
   ``bytes`` instead of ``Any``. Both classes are generic over the
   filehandle (``Lock[IO[bytes]]``), with a PEP 696 default that keeps a
   bare ``Lock`` annotation valid and equal to ``Lock[IO[str]]``,
   matching the default mode of ``'a'``. A mode that is not a literal at
   the call site (a ``Mode``-typed variable, a conditional) falls back
   to the honest ``IO[Any]`` of 4.2.0 through a catch-all overload.
   ``TemporaryFileLock`` and its ``PidFileLock`` subclass are pinned to
   ``IO[str]``. No runtime dependency was added: the type variable
   default comes from a ``typing_extensions`` import that only type
   checkers see.
 * New ``portalocker.types.TextMode`` and ``portalocker.types.BinaryMode``
   aliases drive the overloads above. ``portalocker.types.Mode`` stays a
   single flat ``Literal``, so ``typing.get_args(Mode)`` still returns
   the mode strings themselves and the
   ``mode in typing.get_args(Mode)`` validation idiom keeps working.
 * Migration notes for the stricter typing, in decreasing order of
   likelihood that they hit you:

   - A function annotated ``-> Lock`` that returns a binary-mode lock
     now errors on every checker (``Lock`` is invariant and bare
     ``Lock`` means ``Lock[IO[str]]``). Annotate it
     ``-> Lock[typing.IO[bytes]]``.
   - A bare subclass (``class MyLock(Lock)``) is a text lock. Using it
     with a binary mode silently yields ``IO[str]`` on both mypy and
     pyright while the runtime hands out bytes, so pin it
     (``class MyLock(Lock[IO[bytes]])``) or keep it generic
     (``class MyLock(Lock[IOT])``).
   - Strict mypy older than 1.9 (March 2024) does not understand the
     type variable default and reports "Missing type parameters" on
     every bare ``Lock`` annotation. Strict-mode checking of code using
     bare ``Lock`` needs mypy 1.9 or newer; pyright has understood
     defaults since early 2023, and non-strict mypy is unaffected.
   - Overrides of the ``_get_fh``, ``_get_lock`` and ``_prepare_fh``
     hooks that copied the 4.2.0 signatures (``types.IO``) now fail
     override checks, because the hooks are typed by the class's type
     variable. Re-type them with the subclass's filehandle type,
     ``typing.IO[str]`` for a bare subclass.
   - A generic subclass cannot call ``super().__init__()``: no overload
     binds an unsolved type variable. Run the parent initialization
     through ``Lock._init``, the plain method ``RLock`` itself uses.
   - Two runtime-visible side effects, for code that introspects:
     ``Lock`` and ``RLock`` accept subscription
     (``Lock[typing.IO[bytes]]`` raised ``TypeError`` on 4.2.0), and
     ``RLock.__init__`` now initializes through ``Lock._init`` instead
     of calling ``Lock.__init__``, which monkeypatched constructors
     notice. Everything else is unchanged at runtime.

4.2.0:

 * **Connection policy change**: the ``RedisLock`` subscription now
   lives on a dedicated connection that never retries and never
   reconnects (``retry=Retry(NoBackoff(), 0, supported_errors=())``,
   holder name set at the connection level, RESP2 with maintenance
   notifications disabled), derived per attempt from the command
   connection's pool and inheriting that connection's
   ``health_check_interval`` (a supplied connection left at the redis-py
   default of 0 therefore gets no health-check ping on the subscription
   either, so a silently partitioned link is only noticed through the
   socket, as the module documentation has always advised setting it).
   Previously a killed or dropped holder connection
   was silently resurrected by redis-py's retry machinery: the holder
   resubscribed *without its name*, kept believing it held the lock
   while the channel had already released it, inflated the subscriber
   count, and could never be reaped again, permanently blocking
   exclusive acquisition. Holders on flaky networks now lose their
   locks loudly instead of keeping them incorrectly, which is the
   correctness fix. The command connection keeps its default retry
   policy, and waiter-side blips still only cost one acquire attempt.
   Exotic setups (Sentinel, cluster, custom pools) can supply the new
   ``subscription_connection_factory`` parameter. Note that under
   redis-py's default ``socket_timeout`` of five seconds a read
   stalled that long now counts as a loss, and that a pre-4.2 holder
   on the same channel still resubscribes silently when killed, so the
   guarantee covers a channel once every participant runs 4.2+ (#137)
 * Added loss surfacing to ``RedisLock``: a new
   ``portalocker.LockLostError`` (carrying ``channel``, ``holder_id``
   and the causal exception as ``__cause__``), a ``lost`` property, an
   ``ensure_held()`` check for long critical sections, an ``on_lost``
   callback invoked exactly once per loss on the keep-alive thread,
   and a ``with`` block exit that raises ``LockLostError`` after
   releasing when the body finished cleanly. ``release()`` never
   raises on account of a loss and leaves the loss observable;
   ``acquire()`` on a lost instance resets it (#137, #141)
 * Scoped ``RedisLock`` worker failures to what actually failed: a
   waiter whose subscription dies retries within its timeout budget
   with no process-wide interrupt, while a *held* lock's worker death
   marks the lock lost, and the escalation now catches
   ``BaseException`` (a ``SystemExit`` or ``KeyboardInterrupt``
   landing on the worker no longer dies silently). The
   main-thread interrupt is governed by the new ``interrupt_on_lost``
   parameter, defaulting to True in 4.2 with a ``DeprecationWarning``
   at loss time when left unset; portalocker 5.0.0 flips the default
   to False. Acquisition success is confirmed against the worker's
   state under a lock, so a subscription dying between the winning
   probe and the bookkeeping costs one attempt instead of producing an
   imaginary hold (#141)
 * Made ``RedisLock`` teardown fork safe: a forked child inheriting a
   held lock now only drops its local references on ``release()`` or
   garbage collection, instead of sending UNSUBSCRIBE over the
   inherited socket and silently releasing the parent's lock while the
   parent's own connection stayed healthy and nothing ever told it. The
   per-instance mode lock, which the worker thread takes for every ping
   answer, is also reinitialized in forked children alongside the state
   lock now, so a fork landing inside a ping snapshot no longer hands
   the child a permanently locked lock that would hang its first
   ``release()`` forever. A child that needs the lock must build its
   own instance (#137)
 * Deprecated ``RedisLock.check_or_kill_lock`` (removal in 5.0.0): its
   reap arm kills connections on a caller-chosen timeout without the
   protocol discipline that protects live-but-slow holders inside
   ``acquire``. The new read-only ``RedisLock.probe()`` answers "who
   is on this channel" without side effects (#137)
 * Fixed ``RedisLock`` non-blocking acquisition raising ``AlreadyLocked``
   for the writer that had just won the election. The fail check ran
   before the promotion check, so two ``fail_when_locked`` writers on a
   free channel could both fail. The winner now takes the lock when no
   shared holder remains, so exactly one of two non-blocking contenders
   succeeds. The pre-existing reply-staleness window around the
   uncontended fast path reached non-blocking winners too and is closed
   for blocking and non-blocking writers alike by the confirm probe
   added for #145 (#143)
 * Fixed an elected ``RedisLock`` writer being usurped by a later writer
   with a lower holder id. Holder records now carry an ``elected`` field
   and pending writers defer to an advertised incumbent instead of
   rerunning the election against it. Because a ping reply is a
   snapshot that can predate the election it should have reported, the
   incumbent also holds its promotion while a lower-id newcomer whose
   record still carries ``elected: false`` is visible, since that
   record cannot show whether the peer saw the election, rather than
   promoting past it into a possible second exclusive holder. Records
   keep protocol version 1, 4.0 and 4.1 holders ignore the field and
   keep the old election on mixed channels, so no coordinated upgrade
   is needed. Protection is complete once every writer on a channel
   runs 4.2 or later, at the cost of one extra probe round whenever a
   newcomer's reply raced the incumbent's election (#143)
 * Closed the ``RedisLock`` reply-staleness window that could yield two
   exclusive holders. A ping reply is a snapshot that can predate the
   answering writer's own fast-path promotion: that writer counted a
   single subscriber moments earlier and promoted without ever probing,
   so a contender probing inside the window saw only pending holders,
   elected itself and promoted too. Under reader-mixed contention at
   short check intervals this fired about once per 60 to 200
   acquisitions. Every promoted writer, fast path and election alike,
   now verifies its promotion with a confirm probe run while its
   exclusive record is already visible on the wire. Two freshly
   promoted rivals therefore see each other and resolve
   deterministically by holder id: the lower id keeps the lock and the
   higher id demotes back to a fresh contender, or raises
   ``AlreadyLocked`` after a full release under ``fail_when_locked``. A
   lower-id pending peer that may still be deciding makes the confirm
   probe again rather than conclude from noise, and a rival that will
   never demote itself - a pre-4.2 exclusive holder, or a reader that
   joined on a stale view of its own - demotes the confirming writer
   regardless of id. A subscriber count of one settles the confirm in
   one extra round trip, keeping the uncontended acquire at a few
   milliseconds, and the confirm also catches most promotions built on
   count-preserving churn (#139) after the fact, since it sees the real
   holder set instead of a count (#145)
 * Fixed the probe-reply drain that stretched every reply-staleness
   window in the ``RedisLock`` protocol to around a hundred
   milliseconds: after collecting a reply the drain polled for the next
   one with ``timeout=0``, almost always missed a reply that was
   milliseconds away, and then slept a full jittered drain interval (57
   of 60 three-holder probes took an interval, median 116ms). A missed
   non-blocking read is now followed by one short real poll so replies
   in flight are collected in the same pass, and a probe whose
   subscriber count moves while replies are still outstanding gives up
   at once instead of waiting out the whole reply timeout for a holder
   that already left. The same three-holder probe now takes a couple
   of milliseconds, the reader-mixed contention soak completes about
   twenty times as many acquisitions in the same wall time, and every
   staleness window the protocol still has shrinks by two orders of
   magnitude (#145)
 * ``RedisLock`` with ``fail_when_locked`` now raises only on a
   conclusive probe showing the channel is held. Inconclusive probes
   retry within ``timeout``, which also lets a non-blocking acquire
   succeed after reaping a crashed holder instead of failing
   spuriously, at the cost of non-blocking latency of up to ``timeout``
   on a noisy channel. Pass ``timeout=0`` to keep the strict
   single-attempt behaviour (#143)
 * Tightened ``RedisLock.__exit__`` on two edges: the ``lost`` flag is
   read *after* the release now (the state is sticky through
   ``release``, so a revocation landing in the instant the block exits
   is raised instead of slipping out silently), and a release error can
   no longer replace an exception already leaving the ``with`` body -
   it is chained onto the body's exception as its ``__context__`` with
   a note attached, the same discipline ``Lock.__exit__`` has carried
   since 4.2.0
 * Allowed an ``on_lost`` callback to call ``release()`` on the lock it
   is told about: the callback runs on the keep-alive worker thread and
   the teardown joined that same thread, so the obvious reaction to a
   loss raised ``RuntimeError: cannot join current thread`` after most
   of the teardown had already run. The join is skipped on the worker
   thread now; the thread exits on its own right after the callback
   returns and the instance ends up fully torn down and reusable
 * Fixed a failed ``RedisLock.acquire`` stranding a live subscription
   when the command connection failed *after* the subscribe but before
   the decision (a ``PUBSUB NUMSUB`` timeout, for example): the error
   propagated while the instance stayed subscribed with its worker
   alive, so its pending record blocked every other writer on the
   channel and the instance itself refused the next ``acquire`` as
   already active, until someone called ``release`` on it by hand. A
   probe failure now gets the same treatment as a subscribe failure:
   connection blips burn one attempt and are retried within the
   timeout budget, everything else - interrupts included - releases
   everything first and then propagates, leaving the channel free and
   the instance reusable
 * Fixed ``RedisLock`` hanging forever in ``acquire`` or ``release``
   when the keep-alive worker was told to stop before its thread had
   started running: redis-py's ``PubSubWorkerThread.run`` sets its
   running flag from inside the thread and ``stop()`` clears that same
   flag, so a stop issued in the window between ``start()`` and the
   thread's first instruction was overwritten and the read loop then
   ran forever while the teardown sat in ``join()``. The lock reaches
   that window whenever it tears a fresh subscription down immediately
   (a refused confirm, a lost election, ``fail_when_locked``) and the
   new worker thread has not been scheduled yet. The worker now records
   stop requests in its own event, which the read loop consults before
   every read, so a stop can never be lost
 * Added an opt-in end-to-end self-check to ``RedisLock``
   (``self_check_interval``, default ``None`` meaning off): every
   interval a held lock publishes a liveness ping to its own channel
   and requires its own reply back through the response-channel
   machinery within ``min(self_check_interval, unavailable_timeout)``
   seconds, run on the keep-alive worker's cadence with the held
   subscription still serviced throughout. This closes the half-open
   link hole that socket-level detection cannot see (a partition with
   no TCP reset delivers nothing and errors never). A failed check is
   classified as a connection loss - ``RedisLockSelfCheckError``
   becomes the ``__cause__`` of the ``LockLostError`` - and surfaces
   through exactly the channels a socket-detected loss uses. Costs
   two round trips plus one channel-wide reply round per interval per
   holder, and a broken command path fails the check too, which is
   why it stays opt-in (#146)
 * Added opt-in fencing tokens to ``RedisLock`` (``fencing=True``):
   every exclusive grant runs ``INCR`` on the never-expiring
   ``<channel>-fence`` key right after the confirm probe and exposes
   the result as ``fence_token``, so resources that can check fences
   reject writes from a holder revoked inside the detection window -
   the one window no lock can close by itself. The token is ``None``
   while no fenced grant stands, survives loss and ``release`` for
   forensic use until the next ``acquire``, and is never drawn for
   shared holders. A failed ``INCR`` fails the acquire (transient
   blips burn one attempt, a wrong-typed key raises), so a
   fencing-enabled lock is never held without a token. Only
   fencing-enabled 4.2+ writers bump the counter, so mixed channels
   narrow the guarantee to the writers that opted in (#146)
 * Made the 100% coverage gate measure what it claims: the entire
   Windows locking implementation, the ``LockBase`` base class (the
   timeout generator, the context manager protocol and the retry
   plumbing), the version discovery fallbacks, the redis-less
   ``RedisLock`` stub and the pubsub failure escalation were all
   excluded wholesale via blanket ``pragma: no cover`` comments, so the
   gate passed without those regions ever being measured. Platform
   splits now use the per-OS conditional coverage rules (measured on
   the platform they run on, excluded only where they cannot run), the
   policy-wide exemptions for guard raises (``raise AssertionError``,
   ``raise NotImplementedError``, ``except ImportError:`` and friends)
   are gone from the coverage configuration, and the newly measured
   code is exercised by tests on every platform. The fork-safety hook
   registration was also tagged for the wrong platform: it was excluded
   on POSIX, where it runs, and measured on Windows, where it cannot
   run. Two unreachable defensive ``import msvcrt`` guards inside the
   ``os.name == 'nt'`` branch were removed outright: ``msvcrt`` ships
   with every Windows Python build
 * Fixed two concurrent ``release()`` calls on one ``Lock`` unlocking a
   stranger's lock: both callers passed the held-handle guard, and the
   loser then ran the OS unlock on a closed and possibly reused file
   descriptor, silently dropping whichever lock that descriptor number
   belonged to by then. Every lock now claims its state atomically under
   a per-instance reentrant state lock, so exactly one caller tears the
   lock down and concurrent or reentrant callers no-op
 * Fixed a ``release()`` reentering from a signal handler (the standard
   SIGTERM graceful-shutdown idiom) between the ownership guard and the
   unlink of ``TemporaryFileLock.release`` and ``PidFileLock.release``
   unlinking the lock files of whoever acquired the lock in between. The
   handle is claimed before the first OS call, so the reentrant release
   finds nothing to do and the successor's files survive
 * Fixed a ``KeyboardInterrupt`` escaping ``fh.close()`` during release
   leaving the handle stored after the file was unlinked, which let the
   next release pass the guard and unlink the successor's file. The
   stored handle is cleared before the close is attempted
 * Fixed two threads sharing one ``BoundedSemaphore`` instance both
   taking a slot: the second publication overwrote the first, one exit
   then released the other thread's slot and the orphaned slot stayed
   locked until garbage collection. The publication re-checks the
   already-taken guard in one atomic step now, so the losing thread
   gives its extra slot back and gets a ``LockException`` instead of
   leaking it. The slot sweep itself deliberately runs outside the
   instance state lock, so an ``os.fork`` in another thread cannot
   capture the state lock held across the sweep's OS calls
 * Fixed a ``KeyboardInterrupt`` or ``SystemExit`` landing between a
   ``BoundedSemaphore`` slot lock succeeding and its publication
   stranding the OS lock on a traceback-pinned local, where refcount
   collection never frees it and the slot stays blocked for every
   contender. The sweep now rolls the slot back (un-publishing it
   first when the interrupt landed after publication, guarded by
   identity so another thread's slot stays untouched) and re-raises,
   the same treatment ``PidFileLock`` got for its sidecar
 * Fixed a child forked while any thread held an instance state lock
   deadlocking forever on its first ``release()``, ``acquire()`` or
   interpreter-exit cleanup: the child inherited the lock in its locked
   state, owned by a thread that does not exist there. Every live lock
   instance's state lock is reinitialized in the child via
   ``os.register_at_fork``, the way the standard library's ``logging``
   module protects its handler locks
 * Fixed the after-fork state-lock cleanup crashing with
   ``AttributeError`` when invoked directly on Windows: CPython only
   compiles ``_at_fork_reinit`` into its lock types on builds with
   ``fork``, so the hook now skips state locks without the method and
   is a documented no-op on ``nt``, where nothing ever forks
 * Fixed ``PidFileLock.read_pid`` raising ``UnicodeDecodeError`` for a
   PID file whose bytes the locale encoding cannot decode (arbitrary
   junk on a cp1252 Windows, invalid UTF-8 on POSIX). The file is read
   as bytes and validated as ASCII digits now, so undecodable content
   reads as ``None`` like any other unreadable value, on every platform
   alike
 * Fixed ``PidFileLock.read_pid`` raising ``ValueError`` for a PID file
   holding more than 4300 digits, CPython's integer-conversion limit.
   No real PID needs more than 20 digits, so longer digit runs now read
   as ``None`` like any other junk instead of leaking an exception the
   contract does not allow
 * Fixed ``RLock.release`` zeroing the count and claiming the handle in
   two separate state-lock scopes: an acquire racing into the gap saw
   the count at zero with the handle still published, took the fast
   path, and was handed the very filehandle the release then closed.
   The count transition and the claim are one atomic scope now
 * Fixed a failing ``PidFileLock.acquire`` contender's rollback wiping
   the instance state a winning thread had published concurrently: the
   winner's ``__exit__`` then no-oped and garbage collection of its
   orphaned sidecar freed the OS lock in the middle of the guarded
   block. The rollback only clears the state when its own failed
   sidecar is the published one
 * Fixed ``PidFileLock.acquire`` crashing with ``AssertionError`` (or
   returning ``None`` under ``python -O``) when a signal handler's
   ``release()`` landed between publishing the lock and returning: the
   return value is the locally bound sidecar handle now, never re-read
   from the shared state
 * Documented that two threads racing ``Lock.acquire`` on one instance
   is unsupported: with a per-process locker (POSIX ``lockf``) both
   lock calls succeed, the second publication overwrites the first, and
   the overwritten descriptor's eventual close releases the process's
   record locks on the file. That is inherent to POSIX record locks
   (any descriptor's close drops them), so no publication strategy can
   paper over it; use one instance per thread
 * Hardened the verified acquire of ``TemporaryFileLock`` and the
   ``PidFileLock`` sidecar against reentrant releases: a handle a
   signal handler claimed and closed mid-acquire is retried within the
   remaining timeout budget instead of failing the inode verification,
   and a closed or OS-level-dead handle found by the held-lock
   re-acquire reports the documented compromised-lock ``LockException``
   instead of leaking a raw ``ValueError`` from ``fileno()`` or an
   ``EBADF`` ``OSError`` from ``fstat``
 * Behaviour change: ``Lock`` resolves its path with ``os.path.abspath``
   at construction, so the ``filename`` attribute now holds an absolute
   path. A relative path used to be resolved on every later OS call,
   and an ``os.chdir`` between acquire and release (the daemonize idiom
   does ``chdir('/')``) made release and the interpreter-exit cleanup
   unlink another process's equally-named lock files at the new working
   directory while leaving the lock's own files behind
 * Fixed a ``KeyboardInterrupt`` during ``Lock.acquire`` leaking the
   opened descriptor for the traceback's lifetime when it landed in the
   retry sleep, and leaving the OS lock held by an untracked descriptor
   (with ``release`` a silent no-op) when it landed between the
   successful lock and the publication of the handle. Every failed exit
   from ``acquire``, interrupts included, now unlocks and closes the
   descriptor first; ``PidFileLock.acquire`` rolls its sidecar back the
   same way
 * Fixed the interpreter-exit cleanup skipping a ``TemporaryFileLock``
   or ``PidFileLock`` constructed before a fork and acquired inside the
   child: the owning pid was recorded at construction only, so the
   child's exit left its lock file, and for ``PidFileLock`` a stale PID
   payload, behind. Ownership is re-recorded on every fresh acquire.
   Also documented that a ``with lock:`` block entered before a fork
   runs ``__exit__`` in both processes, so the daemonize pattern must
   fork outside the block or leave the child via ``os._exit``
 * Fixed ``RLock`` losing acquire counts when two threads nested
   acquires on one instance: the bare read-modify-write let one
   increment overwrite the other, and the later releases closed the
   file while a hold was still outstanding. The counter transitions run
   under the instance state lock now, which also closes the equivalent
   lost update on free-threaded (no-GIL) builds
 * Fixed ``PidFileLock.__exit__`` replacing the ``with`` body's own
   exception with a release error and ignoring
   ``raise_on_release_error`` in both directions: the POSIX release
   leaked unlink errors with the flag unset and the Windows release
   swallowed them with it set. The exit path routes through
   ``Lock.__exit__`` now (release failures are chained onto the body's
   exception instead of masking it) and ``PidFileLock.release`` follows
   the flag: unlink failures are logged by default and raised in strict
   mode
 * Fixed ``TemporaryFileLock`` and ``PidFileLock`` rejecting the
   ``raise_on_release_error`` keyword their documentation described:
   both constructors accept and forward it now
 * Fixed the Windows unlink retry of ``TemporaryFileLock.release``
   letting every non-``PermissionError`` failure escape regardless of
   ``raise_on_release_error``, unlike the POSIX path, and sleeping once
   more after its final failed attempt. Non-retryable errors follow the
   flag contract now and the trailing sleep is gone
 * Behaviour change: ``PidFileLock.acquire`` no longer normalizes plain
   ``LockException`` failures from the sidecar to ``AlreadyLocked``.
   ``AlreadyLocked`` means contention and nothing else; a terminal
   backend failure (``ENOLCK``, an unsupported filesystem) propagates
   as itself instead of telling callers to retry a failure retrying
   cannot fix
 * Fixed lock exceptions being unpicklable when they carried an open file
   object on ``fh``, which made every contention raised inside a
   ``multiprocessing`` worker crash the result pipe with
   ``MaybeEncodingError: ... cannot pickle 'TextIOWrapper'`` instead of
   delivering ``AlreadyLocked`` to the parent. Pickling now drops the
   handle (an integer descriptor is kept) and the new ``fh_name``
   attribute preserves the file's name as a plain string, recursively
   for wrapped lock exceptions. ``copy.deepcopy`` drops the handle the
   same way, while ``copy.copy`` keeps ``fh`` shared with the original
   via an explicit ``__copy__``, since a shallow copy never leaves the
   process where the handle is valid. A handle whose ``name`` lookup
   raises (a detached ``io.TextIOWrapper``) no longer breaks exception
   construction
 * Fixed the ``AlreadyLocked`` raised by ``Lock.acquire`` with
   ``fail_when_locked=True`` having ``strerror=None`` with the OS message
   buried inside a wrapped inner exception. The wrap now propagates the
   locker's own arguments, so ``.strerror`` is populated at the ``Lock``
   level as the migration guide promises. ``args[0]`` is therefore now
   the original ``OSError`` (POSIX) or error code (Windows) instead of
   the inner lock exception, which stays reachable as ``__cause__``.
   The wrap also forwards ``fh`` and ``holder_pid`` from the inner
   exception, so ``fh_name`` and the holder PID survive a pickle across
   a multiprocessing boundary, where ``__cause__`` does not
 * Behaviour change: a failing POSIX module-level ``unlock`` now raises
   ``portalocker.LockException`` instead of leaking the raw ``OSError``,
   matching what the Windows unlock has always done. The ``OSError``
   (and its ``errno``) stays reachable through ``args[0]`` and
   ``__cause__``. The NFS-specific ``EOFError`` is wrapped as well,
   matching what ``lock`` already did
 * Deprecated ``exceptions.FileToLarge``: no version of this package has
   ever raised it, so code catching it catches nothing. The class stays
   for backwards compatibility and now emits a ``DeprecationWarning`` on
   instantiation
 * Corrected the exception documentation: the docs claimed every raise
   passes the ``LOCK_FAILED`` code as ``args[0]``, but the POSIX lockers
   put the originating ``OSError`` there. Both real shapes are now
   described, the doctests build the honest POSIX shape, the module-level
   POSIX ``lock``/``unlock`` docstrings note that a raw
   ``(lock, unlock)`` callable tuple owns its own error translation, and
   the README ``'r+'`` example now creates its file first
 * Fixed ``RedisLock`` stale-holder cleanup killing healthy holders of
   other channels. The cleanup prefix-matched ``CLIENT LIST`` names, so a
   probe on channel ``a`` matched the holders of a channel named
   ``a-lock-b`` (whose connections are named ``a-lock-b-lock-<id>``) and
   killed them, along with any unrelated client whose name happened to
   start with ``a-lock-``. Client names are now matched exactly against
   the ``<channel>-lock-<32 character hex holder id>`` shape, and the
   bare legacy ``<channel>-lock`` name is still reaped as before (#142)
 * Fixed ``RedisLock`` sleeping out a jittered ``check_interval`` before its
   first acquisition attempt, which cost an uncontended acquire roughly
   250ms for nothing. The retry generator now yields immediately and only
   sleeps between attempts. The probe poll loops stay paced because their
   ``get_message(timeout=...)`` calls block on their own (#144)
 * Behaviour change: acquiring a ``RedisLock`` instance that is already
   holding a lock now raises ``portalocker.LockException`` instead of
   ``AssertionError``. The assert was the only re-acquire guard and
   ``python -O`` strips asserts, which silently orphaned the worker thread
   and left a phantom holder on the channel (#144)
 * Documented a known mixed-version limitation of ``RedisLock``: holders on
   portalocker 3.2.0 and older share one connection name, so one live plus
   one crashed legacy holder on a channel cannot be told apart and block
   waiters until the crashed holder's TCP connection dies on its own (#144)
 * Made ``RedisLock`` teardown exception safe. ``release`` now runs every
   teardown step even when an earlier one fails, clears ``thread``,
   ``pubsub`` and a self-created connection regardless, and re-raises only
   the first error, so a failing ``UNSUBSCRIBE`` (Redis unreachable while
   the lock was held) no longer leaves a stale ``pubsub`` behind that made
   every later ``acquire`` on the instance fail its already-active guard
   (#140)
 * Fixed the ``RedisLock`` rollback for a worker thread that fails to
   start: the never-started thread is no longer joined, so the original
   error propagates out of ``acquire`` instead of ``RuntimeError: cannot
   join thread before it is started``, and the subscribed pubsub no longer
   leaks. A rollback that fails as well is logged instead of replacing the
   original error (#140)
 * ``RedisLock.release`` no longer checks a fresh connection out of the
   pool purely to send ``UNSUBSCRIBE`` for a subscription the worker
   thread already discarded when it stopped. The unsubscribe now only runs
   when the pubsub still owns a connection, which is also what made
   ``RedisLock.__del__`` fail loudly at interpreter shutdown (#140)
 * ``RedisLock.__del__`` is now best effort and suppresses all errors
   instead of surfacing them as interpreter-level "Exception ignored in"
   messages during garbage collection or shutdown (#140)
 * Fixed a contended ``RedisLock`` with a self-created connection (no
   ``connection=`` argument) killing its own worker thread and delivering a
   ``KeyboardInterrupt`` to the main thread. The release between retries
   closed and cleared the connection while ``acquire`` kept resubscribing on
   a stale reference, so ``channel_handler`` failed its connection assert
   and the failure was escalated to the main thread. Retries now drop only
   the subscription and keep the connection; the connection is closed on
   final release or when ``acquire`` gives up (#136)
 * Fixed a ``RedisLock`` probe reading at most one reply per polling
   interval, which capped a probe at roughly ten replies inside the default
   one second ``unavailable_timeout`` no matter how fast the holders
   answered. On a channel with more holders than that every probe came up
   short and killed healthy holders whose replies were sitting unread in
   the prober's own buffer. The reply loop now drains all buffered replies
   within each interval, so the interval paces the polling instead of
   capping the throughput (#138)
 * Closed three ``RedisLock.acquire`` races that could let two writers both
   conclude they held the lock exclusively. Subscribing now waits for the
   server's subscribe confirmation instead of sleeping 10ms, so a subscriber
   count can no longer run before the server registered the subscription.
   Mode promotions and ping answers now serialize on a ``threading.Lock``,
   so a probe can no longer read a torn or stale ``pending`` from a writer
   mid-promotion. A probe now re-checks the subscriber count immediately
   before pinging as well as after collecting replies. Count-preserving
   churn between those two checks remains undetectable because ``PUBSUB
   NUMSUB`` reports counts rather than identities, and is tolerated because
   losing waiters retry. Also documented that ``RedisLock`` requires a
   single standalone Redis endpoint, since ``PUBSUB NUMSUB`` is node-local
   in cluster and replica setups (#139)
 * Fixed a 4.0.0 regression where garbage collection of a lock object tore
   down a held lock: ``LockBase.__del__`` released the OS lock, closed the
   filehandle and, for ``TemporaryFileLock`` and ``PidFileLock``, unlinked
   the lock file the moment the wrapper was collected. The throwaway idiom
   ``fh = Lock(path).acquire()`` therefore lost mutual exclusion instantly,
   since only the filehandle stays referenced. The finalizer is removed,
   restoring the 3.2.0 semantics, and ``TemporaryFileLock`` still cleans
   up a lock held at interpreter exit through its ``atexit`` handler.
   That handler resolves a weak reference, so the exit cleanup needs the
   wrapper to still be referenced. A wrapper discarded mid-run leaves
   the lock file behind at exit, with the lock itself released once the
   filehandle is closed or collected
 * ``release()`` now honours ``raise_on_release_error=False`` on the
   ``Lock`` and ``TemporaryFileLock`` teardown paths:
   ``TemporaryFileLock.release()`` suppressed only ``FileNotFoundError``
   from the unlink, so for example a ``PermissionError`` from a read-only
   directory escaped despite the default and could replace an exception
   already leaving a ``with`` block. Suppressed release errors are now
   logged at warning level instead of disappearing, which also means
   that with no logging configured they print to stderr through Python's
   last-resort handler. That is intentional visibility for previously
   silent failures, not a new bug. ``Lock.__exit__`` guarantees the
   block's own exception wins whether or not ``raise_on_release_error``
   is set, with the release error chained on as its ``__context__``, and
   the chain is kept free of the reference cycle that a release error
   raised while the body exception was in flight used to create.
   ``PidFileLock`` overrides ``__exit__`` but routes it through
   ``Lock.__exit__`` and its release honours the flag as well, both
   fixed in this release by the ``PidFileLock.__exit__`` bullet above
 * Fixed ``LockBase.__delete__`` releasing the wrong object: deleting a
   lock stored as a class attribute (``del owner.attribute``) called
   ``release()`` on the owner instead of the lock, raising
   ``AttributeError`` and leaving the lock held. The lock now releases
   itself
 * Corrected the 4.0.0 changelog entry that claimed ``Lock.release()``
   "continues suppressing unlock and close errors by default": 3.x
   propagated those errors, so the suppression was a 4.0.0 behaviour
   change. The default stays as documented in 4.0.0, now with the
   warning-level logging described above
 * Behaviour change: the module-level ``lock()`` now validates its flags
   on every platform, before any system call. Flags carrying
   ``LockFlags.UNBLOCK`` raise ``RuntimeError`` (on POSIX they used to
   silently *release* the held lock, since the bit went straight through
   to ``fcntl``). ``SHARED | EXCLUSIVE`` raises ``RuntimeError``. A flag
   set naming no lock type at all (``LockFlags(0)`` or ``NON_BLOCKING``
   alone) raises ``RuntimeError`` on every platform instead of on POSIX
   only
 * Fixed the ``MsvcrtLocker`` fallback table for ``LK_*`` constants
   missing from ``msvcrt``. The old values were shifted against the real
   ``<sys/locking.h>`` numbers, so a "blocking lock" through the fallback
   would have issued an *unlock* (``LK_LOCK`` fell back to the
   ``LK_UNLCK`` value). The corrected values also now live on the locker
   instance instead of being ``setattr``'d onto the shared stdlib
   ``msvcrt`` module
 * ``Win32Locker.lock`` now wraps ``OSError`` (for example a stale file
   descriptor handed to ``msvcrt.get_osfhandle``) in ``LockException``,
   matching the unlock path. Previously the raw ``OSError`` escaped
   ``lock()``
 * ``Win32Locker`` now creates a fresh ``OVERLAPPED`` structure for every
   ``LockFileEx``/``UnlockFileEx`` call instead of reusing one cached
   instance across calls and threads, which the Win32 API contract
   forbids
 * ``python -m portalocker combine`` now reads and assembles all of its
   inputs before opening ``--output-file``. It used to truncate the
   output file first, so a non-ASCII byte in an input destroyed a
   pre-existing build and died with a raw traceback. Decode failures in
   ``README.rst`` and ``LICENSE`` now log the same snippet, naming the
   offending file, that the source modules already got
 * Behaviour change: without the optional redis dependency installed,
   ``portalocker.RedisLock`` is now a stub class whose constructor raises
   ``ImportError`` naming the dependency and the install command
   (``pip install "portalocker[redis]"``). It used to be ``None``, so
   constructing it failed with ``TypeError: 'NoneType' object is not
   callable``. Code that compared ``RedisLock is None`` to detect the
   extra should try constructing it and catch ``ImportError`` instead
 * Removed the legacy universal-newline (``U``) mode strings from the
   ``portalocker.types.Mode`` literal. Python 3.11 removed them, and 3.10
   only accepted them with a warning, so this narrows the static typing
   contract only and changes nothing at runtime
 * Documented that a blocking ``msvcrt`` lock retries ten times at one
   second intervals and then raises, instead of blocking indefinitely
   like POSIX, and added the missing 4.0.0 migration note for
   ``LockfLocker``: it silently used ``flock`` up to 3.2.0, and the
   switch to real ``lockf`` changes same-process contention, makes
   closing any descriptor for the file drop the locks, and leaves a 3.x
   holder and a 4.x holder unable to exclude each other on Linux
 * Fixed ``Lock.acquire`` leaking an open, still locked filehandle when
   preparing the file failed after the lock was taken, for example mode
   ``w`` on a macOS append-only (``chflags uappnd``) file, where the
   deferred truncate raises ``EPERM``. ``self.fh`` was never assigned, so
   ``release`` was a no-op while the escaping traceback pinned the handle
   alive and the file stayed locked indefinitely. The handle is now
   unlocked and closed before the original error escapes
 * Behaviour change: ``Lock.acquire`` now retries only contention, which
   the locking backend reports as ``AlreadyLocked``. A plain
   ``LockException``, such as ``flock`` refusing a FIFO or an NFS/SMB
   mount without locking support, ``ENOLCK``, or the ``EOFError`` some
   NFS setups raise from ``fcntl``, is permanent: it is now raised
   immediately instead of being retried for the whole timeout, because
   retrying cannot make a filesystem grow locking support. With
   ``fail_when_locked=True`` it is no longer wrapped in
   ``AlreadyLocked``, which claimed somebody held a lock on a filesystem
   that cannot lock at all. The same classification reaches
   ``BoundedSemaphore``: a plain ``LockException`` while probing a slot
   used to be mistaken for a taken slot and skipped, it now propagates
   and aborts the acquire. Custom lockers must raise ``AlreadyLocked``
   for contention to keep being retried, as the bundled lockers already
   do
 * Fixed ``LockBase._timeout_generator`` sleeping past its deadline by up
   to one full ``check_interval``: a contended ``Lock(timeout=0.5,
   check_interval=3)`` gave up after roughly 3 seconds instead of 0.5.
   Every sleep is now capped at the time remaining until the deadline.
   ``RedisLock`` is unaffected, it overrides the generator with its own
 * Fixed the "timeout has no effect in blocking mode" warning firing
   twice for a ``Lock`` built with an explicit timeout (at construction
   and again on every ``acquire``), pointing at portalocker's own source
   instead of the caller, and firing for ``RLock``,
   ``TemporaryFileLock`` and ``PidFileLock`` instances constructed
   without any timeout argument, which failed user suites running with
   ``filterwarnings = error``. The subclasses now forward ``None`` so the
   default timeout no longer counts as caller-provided, and the warning
   fires at most once per lock instance, with a stacklevel computed by
   walking past portalocker's internal frames so it names the caller's
   file from every entry point, subclass constructors included
 * Behaviour change: ``RLock.acquire`` on an instance whose acquire count
   claims the lock is held while no filehandle exists now raises
   ``portalocker.LockException`` instead of relying on a bare ``assert``,
   which ``python -O`` strips, silently handing the caller ``None`` as
   the filehandle
 * Fixed positioned writes for ``Lock`` modes containing ``w`` on POSIX.
   The deferred-truncation ``a`` substitution left ``O_APPEND`` set, so
   the kernel ignored seek positions and ``fh.write('x'); fh.seek(0);
   fh.write('y')`` produced ``'xy'`` where the builtin ``open(mode='w')``
   produces ``'y'``. The append flag is now cleared once the truncation
   is done. Windows offers no way to drop the flag from an open handle,
   so there the append semantics remain and are documented
 * Behaviour change: fixed ``TemporaryFileLock.acquire`` destroying a held
   lock when a third party unlinked or replaced the lock file (a tmp
   cleaner sweeping ``/tmp`` is enough). The inode re-check introduced with
   the 4.0.0 split-brain fix released and closed the caller's live
   filehandle on the mismatch. With the default timeout it then silently
   re-acquired a new inode (an unlocked window a competitor could win,
   with the caller's original handle left closed), and with ``timeout=0``
   it raised ``AlreadyLocked`` after having dropped the lock it actually
   held. Re-acquiring while holding a still-valid lock file is now an
   idempotent no-op returning the held filehandle, and a held lock whose
   path was unlinked or replaced externally now raises ``LockException``
   and leaves the held filehandle untouched instead of closing it. A
   ``PidFileLock`` re-acquire runs the same verification on its sidecar.
   On both classes ``release`` now also skips the unlink, with a warning
   in the log, when the held handle no longer names the path, so a
   compromised holder cannot delete the lock file a competitor has since
   created. The inode comparison uses ``os.path.samestat``, which checks
   the device as well as the inode
 * Fixed the ``TemporaryFileLock.acquire`` verification retry restarting
   the full timeout for every attempt, which compounded the worst-case
   wall time to roughly ``timeout**2 / check_interval``. The retries now
   share a single deadline and every retry is only handed the remaining
   budget
 * Fixed ``PidFileLock.acquire`` on an instance that already holds the
   lock dropping the held OS lock mid-call: the old sidecar ``Lock`` was
   overwritten, and the discarded object's teardown released the lock
   before the replacement re-acquired it, a window another process could
   win. A second acquire on a holding instance is now an idempotent no-op
   that touches neither the sidecar lock nor the PID file
 * Fixed ``PidFileLock`` ignoring its instance-level ``timeout`` and
   ``check_interval`` when acquiring with ``fail_when_locked=False``: the
   sidecar ``Lock`` was built from the per-call arguments only, so a
   ``None`` argument silently selected the five second module default
   instead of the instance attribute, making
   ``PidFileLock(path, timeout=0.4).acquire()`` block for five seconds
   while ``acquire(timeout=0.4)`` behaved. The call arguments are now
   coalesced with the instance attributes first, per the documented
   ``LockBase`` contract
 * Fixed a contender interrupted while waiting for a ``PidFileLock``
   destroying the live holder's lock on its own exit. ``acquire`` stored
   the sidecar ``Lock`` before taking it and only ``except Exception``
   cleared it, so a ``KeyboardInterrupt`` or ``SystemExit`` (a SIGTERM
   handler calling ``sys.exit`` is the usual daemon idiom) left the
   instance claiming a lock it never took, and its release, explicit or
   via the exit handler, unlinked the PID and sidecar files belonging to
   the actual holder, letting the next acquirer create a second holder.
   The sidecar reference is now only published after a fully successful
   acquire, and ``release`` additionally refuses to unlink anything when
   the sidecar ``Lock`` no longer holds a filehandle. An interrupt
   arriving between taking the sidecar lock and publishing it now rolls
   the sidecar back as well, where it previously stranded the OS lock on
   a local variable that only garbage collection could release, so a
   pinned traceback kept every contender blocked
 * Behaviour change: ``PidFileLock`` used as a context manager now raises
   ``AlreadyLocked`` on entry when another process holds the lock but its
   PID cannot be read (missing, unreadable or invalid PID file). It used
   to return ``None`` in that case, which the documented contract defines
   as "this process is the holder", so a chmod'ed or deleted PID file made
   callers run their exclusive block next to a live holder
 * ``PidFileLock.read_pid`` now only accepts a plain positive ASCII
   decimal and reports anything else as unreadable (``None``). It used to
   parse everything ``int`` accepts, including ``-1``, ``0``, ``+7``,
   ``1_000`` and non-ASCII digits, and the obvious consumer feeds the
   result to ``os.kill``, where ``-1`` signals every process the user owns
 * Fixed ``PidFileLock`` publishing the PID by truncating the PID file in
   place, which let a concurrent reader observe the previous (possibly
   dead) holder's PID or an empty file mid-write. The PID is now written
   to a temporary file next to the PID file and moved over it with
   ``os.replace``, so readers see either the old complete PID or the new
   complete PID
 * Fixed the Windows ``PidFileLock.release`` path unlinking the PID file
   after releasing the sidecar lock, which could delete the PID a fast
   successor had already published. The PID file, which carries no OS lock
   on any platform, is now unlinked before the sidecar release, mirroring
   the POSIX ordering
 * ``TemporaryFileLock`` and ``PidFileLock`` now annotate ``filename`` as
   ``types.Filename`` like ``Lock`` does, so passing a ``pathlib.Path``,
   which always worked at runtime, no longer fails static type checking
 * Documentation fix: the 4.1.0 documentation gave ``BoundedSemaphore``
   two contradicting ``fail_when_locked`` contracts. The constructor
   docstring promised that a full semaphore raises ``AlreadyLocked``
   straight away, while ``acquire`` documented what the code has
   actually done since 3.2.0: the flag is consulted only once the
   ``timeout`` has expired. The runtime behaviour is unchanged and the
   constructor docstring was the one corrected. A full semaphore retries
   for the whole timeout and then raises ``AlreadyLocked``, or returns
   ``None`` with ``fail_when_locked=False``. Both the timing and that
   ``None`` return diverge from the other lock classes and are now
   called out loudly in the documentation
 * Behaviour change: acquiring a ``BoundedSemaphore`` or
   ``NamedBoundedSemaphore`` instance that already holds a slot now
   raises ``portalocker.LockException`` instead of ``AssertionError``.
   The assert was the only re-acquire guard and ``python -O`` strips
   asserts, so a second acquire silently consumed a second slot,
   overwrote the reference to the first and starved competitors of a
   slot nobody could release anymore
 * Fixed the ``BoundedSemaphore`` default-name ``DeprecationWarning``
   being attributed to portalocker's own source (``stacklevel=1``). It
   now points at the constructing caller, so it names the code to fix
   and deduplicates per call site instead of once globally
 * Fixed ``TemporaryFileLock`` and ``PidFileLock`` registering one
   ``atexit`` callback per constructed instance and never unregistering
   it, which grew without bound in long-running processes churning
   through short-lived locks. A single module level hook registered once
   at import now releases whichever locks are still held at interpreter
   exit
 * The interpreter-exit cleanup for ``TemporaryFileLock`` and
   ``PidFileLock`` no longer releases locks a forked child inherited
   from its parent: the exit hook now only releases locks constructed by
   the exiting process itself. The child inherits the live lock objects,
   and its normal exit unlinked the parent's lock files while the parent
   still believed it held them, breaking the classic acquire-then-fork
   daemonize sequence. Together with 4.2.0's removal of lock teardown at
   garbage collection time this closes that fork hole for locks acquired
   before forking. A lock constructed in the parent but acquired inside
   a forked child belongs to the child: ownership is re-recorded on
   every fresh acquire (fixed in this release as well), so that child's
   exit cleans its lock up
 * Behaviour change: ``portalocker.open_atomic`` now raises
   ``FileExistsError`` when the destination already exists on entry,
   matching its documentation and the publication-time race. It raised
   ``AssertionError`` before
 * Fixed a 4.0.0 regression in ``portalocker.open_atomic``: publication
   uses a hard link on POSIX, which hard-failed on filesystems without
   hard link support (exFAT and some SMB, NFS and FUSE mounts) where
   3.2.0's rename worked, and the cleanup then deleted the freshly
   written payload as well. Publication now falls back to an existence
   check plus rename on those filesystems. The fallback still publishes
   content atomically but cannot reliably refuse concurrent publishers,
   so the strong no-replace guarantee continues to require hard link
   support, as the documentation now states
 * Behaviour change: when ``open_atomic`` fails to publish, for any
   reason, the temporary file is now kept and the raised exception names
   its path, where the payload was previously deleted without a trace.
   An exception from the caller's body, on the other hand, now removes
   the temporary file that used to be leaked, and a body that closes the
   handle itself no longer breaks publication because the payload is
   synchronized through a fresh descriptor
 * Fixed ``open_atomic`` publishing destinations with the private
   ``0o600`` permissions of its temporary file. The temporary file is
   now created with mode ``0o666`` so the kernel applies the process
   umask at creation, and the destination carries the permissions a
   plain ``open`` would have produced, without portalocker ever touching
   the process-wide umask
 * Documented two ``BoundedSemaphore`` operational hazards: a slot file
   deleted externally mid-hold silently admits an extra holder, and the
   default directory is the tmp-cleaner-patrolled system temporary
   directory, so long-running semaphores need a private directory exempt
   from cleanup. Also documented that ``open_atomic`` does not fsync the
   directory entry, so the published name itself is not guaranteed
   durable across power loss

4.1.0:

 * Documentation release. No runtime behaviour changed; the only edits to
   executable code replaced two ``...`` bodies on the abstract
   ``LockBase.acquire``/``LockBase.release`` stubs with docstrings.
 * Every module, class, function, private helper and dunder method in the
   package now carries a Google-style docstring. ``ruff``'s pydocstyle rules
   are enabled for ``portalocker/`` with no exemptions
 * Added seven narrative guides: quickstart, lock types, platform behaviour,
   Redis locks, the ``combine`` CLI, troubleshooting, and a 3.x to 4.0.0
   migration guide. The API reference moved under ``docs/api/`` and a
   changelog page was added
 * ``docs/platforms.rst`` documents the advisory-versus-mandatory
   distinction, ``flock`` versus ``lockf``, msvcrt versus pywin32, and the
   networked-filesystem caveats that cause most locking confusion
 * ``docs/cli.rst`` documents the combiner's ASCII-only requirement on
   ``portalocker/*.py``, ``README.rst`` and ``LICENSE``, which was previously
   only discoverable by reading ``__main__.py``
 * Doctests now run for ``docs/*.rst`` and ``README.rst`` as well as the
   package, so every documented example is executed on each supported
   platform and interpreter. No ``# doctest: +SKIP`` remains anywhere
 * Fixed the README telling readers to unlock a filehandle it had already
   closed, which raised ``ValueError: I/O operation on closed file``
 * Fixed the README demonstrating ``BoundedSemaphore`` without a ``name``,
   which the library itself deprecates in favour of ``NamedBoundedSemaphore``
 * Removed the obsolete Python 2 installation section from the README

4.0.0:

 * Fixed ``open_atomic()`` replacing a destination created while its context
   was open on POSIX; publication now raises ``FileExistsError`` and preserves
   the concurrent winner (#114)
 * Python 3.10 or later is now required; Python 3.9 (EOL) support dropped
 * ``pywin32`` is no longer installed by default on Windows; the msvcrt-based
   locker is the default and works dependency-free for exclusive locks.
   Shared locks on Windows require ``portalocker[win32]``, and an informative
   ``ImportError`` is raised otherwise (#104)
 * POSIX lock exceptions now populate ``.strerror`` and pass the message as
   a second positional argument, matching the Windows exception contract.
   This changes the ``str()`` output of these exceptions on POSIX from the
   bare ``OSError`` text to a 2-tuple repr
 * ``LockBase`` is now generic over the acquire return type (typing-only
   change; downstream ``Lock`` subclasses are unaffected)
 * Added ``PidFileLock`` for pidfile-based locking (#106)
 * Added ``PidFileLock.fail_closed()`` for ownership-only contexts; contention
   raises ``AlreadyLocked`` before entering the body and exposes the competing
   PID through ``AlreadyLocked.holder_pid`` when readable (#118)
 * Packaging switched to the ``uv_build`` backend; releases are published to
   PyPI through GitHub Actions Trusted Publishing
 * ``python -m portalocker combine``: ``--output-file`` now opens lazily;
   the vendored single-file output correctly includes ``RedisLock`` (it was
   always ``None`` before); the smoke-run now uses ``sys.executable``
   (fixes Windows)
 * Fixed ``PidFileLock`` ignoring ``timeout`` when ``fail_when_locked=False``;
   all PID-publication failures now transactionally release the sidecar and
   preserve the publication error if cleanup also fails (#116)
 * Fixed a ``TemporaryFileLock``/``PidFileLock`` unlock-then-unlink race that
   could let two processes hold the same lock (split-brain); release now
   unlinks before unlocking on POSIX and acquire re-verifies file identity
   (inode) after locking (#115)
 * Fixed ``BoundedSemaphore`` staying permanently "Already locked" after a
   non-contention error (e.g. a missing directory)
 * Fixed ``RedisLock`` crashed-holder detection: the liveness check was
   always satisfied by its own subscribe confirmation, so dead holders were
   never reaped; the ping is now published only after the subscription is
   confirmed active, pubsub connections no longer leak on the reap path,
   ``fail_when_locked=True`` fails fast instead of polling the full timeout,
   internally-created connections are closed on release, and a failed
   ``acquire()`` rolls back cleanly so the lock can be retried
 * Added shared ``RedisLock`` readers through ``LockFlags.SHARED``. Waiting
   writers gate new readers to prevent starvation, holder-specific heartbeats
   preserve stale-client cleanup, and legacy Redis lock responses are treated
   as exclusive for mixed-version safety (#124)
 * Fixed ``FlockLocker``/``LockfLocker`` on POSIX to use their named syscall
   (previously silently used the global ``LOCKER``); the module-level
   ``lock()``/``unlock()`` on POSIX now accept all documented ``LOCKER``
   forms (tuple/instance/class)
 * Fixed the Windows msvcrt locker locking from the current file position
   instead of byte 0 for raw file descriptors, which could break mutual
   exclusion on files larger than 64KiB; unexpected Win32 errors now raise
   ``LockException`` per the documented contract
 * ``RedisLock`` tests now run everywhere via ``fakeredis``, with a live
   Redis server still tested in CI
 * Behaviour change: ``Lock.release()`` now suppresses unlock and close
   errors by default, where 3.x propagated them (and an unlock failure
   skipped the close). Closing is always attempted and the file handle
   reference is cleared. Callers can opt into reporting cleanup failures
   with ``Lock(..., raise_on_release_error=True)`` (#117)
 * ``TemporaryFileLock.release()`` and ``PidFileLock.release()`` are now
   no-ops when the object does not hold the lock, so a stale object (double
   release, or garbage collection of a failed acquire) can no longer unlink
   the lock file out from under the current holder
 * ``TemporaryFileLock`` no longer keeps a strong ``atexit`` reference to
   itself, so unused instances can be garbage collected; cleanup at
   interpreter exit still happens via a weak reference
 * ``NamedBoundedSemaphore`` is now exported from the top-level
   ``portalocker`` namespace

For newer changes please look at the comments for the Git tags:
https://github.com/WoLpH/portalocker/tags

For more details the commit log for the master branch could be useful:
https://github.com/WoLpH/portalocker/commits/master

1.5:

 * Moved tests to prevent collisions with other packages

1.4:

 * Added optional file open parameters

1.3:

 * Improved documentation
 * Added file handle to locking exceptions

1.2:

 * Added signed releases and tags to PyPI and Git


1.1:

 * Added support for Python 3.6+
 * Using real time to calculate timeout

1.0:

 * Complete code refactor.
   
   - Splitting of code in logical classes
   - 100% test coverage and change in API behaviour
   - The default behavior of the `Lock` class has changed to append instead of
     write/truncate.

0.6:

 * Added msvcrt support for Windows

0.5:

 * Python 3 support

0.4:

 * Fixing a few bugs, added coveralls support, switched to py.test and added
   100% test coverage.

    - Fixing exception thrown when fail_when_locked is true
    - Fixing exception "Lock object has no attribute '_release_lock'" when
      fail_when_locked is true due to the call to Lock._release_lock() which
      fails because _release_lock is not defined.

0.3:

 * Now actually returning the file descriptor from the `Lock` class

0.2:

 * Added `Lock` class to help prevent cache race conditions

0.1:

 * Initial release
