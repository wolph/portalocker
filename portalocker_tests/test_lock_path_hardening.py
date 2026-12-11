"""Lock paths open the way ``open`` opens them, pid files stay hardened.

`Lock._get_fh` is the released one. A symlink at the lock path is
followed, a file with a second hard link and a device lock like any
other file, and a FIFO is opened the way the builtin ``open`` opens it.
The 2026 security audit refused all of those on POSIX for a while. That
guard was taken back because it broke lock files kept behind a symlink,
files in hard-linked snapshot trees and locks on devices, so the first
half of this module pins the behaviour of 4.4.2.

The second half pins the hardening that stayed:

- `PidFileLock._read_pid` reads a bounded amount from a regular file
  only and never blocks on a FIFO (finding 12 of run-2).
- `PidFileLock._write_pid` publishes through an exclusively created,
  randomly named temporary file (finding 13).
"""

from __future__ import annotations

import contextlib
import errno
import io
import os
import pathlib
import stat
import typing

import pytest

import portalocker
from portalocker import exceptions
from portalocker.types import Mode

posix_only = pytest.mark.skipif(
    os.name != 'posix',
    reason='symlinks, hard links, FIFOs and devices are set up the POSIX way',
)

#: Every mode the comparison against 4.4.2 ran, for `Lock` and `RLock`.
_LOCK_MODES: list[str] = ['a', 'a+', 'w', 'w+', 'r', 'r+', 'rb', 'ab']


@posix_only
@pytest.mark.parametrize('lock_class', [portalocker.Lock, portalocker.RLock])
@pytest.mark.parametrize('lock_mode', _LOCK_MODES)
def test_lock_follows_a_symlink_at_the_lock_path(
    tmp_path: pathlib.Path,
    lock_class: type[portalocker.Lock[typing.Any]],
    lock_mode: str,
) -> None:
    """A symlinked lock path locks the link target and keeps the link.

    Read modes included: a shared configuration file reached through a
    link is locked in place. The write modes truncate the target after
    the lock is taken, exactly as they truncate a plain file.
    """
    target: pathlib.Path = tmp_path / 'target.txt'
    target.write_text('content')
    link: pathlib.Path = tmp_path / 'lock'
    link.symlink_to(target)

    lock: portalocker.Lock[typing.Any] = lock_class(
        link,
        typing.cast('Mode', lock_mode),
        timeout=0,
    )
    fh: typing.IO[typing.Any] = lock.acquire()
    try:
        assert fh.name == str(link)
        assert os.path.samestat(os.fstat(fh.fileno()), target.stat())
        contender: portalocker.Lock[typing.IO[str]] = portalocker.Lock(
            target,
            'a',
            timeout=0,
            fail_when_locked=True,
        )
        with pytest.raises(exceptions.AlreadyLocked):
            contender.acquire()
    finally:
        lock.release()

    assert link.is_symlink()
    assert target.read_text() == (
        '' if lock_mode.startswith('w') else 'content'
    )


@posix_only
@pytest.mark.parametrize('lock_mode', ['a', 'a+', 'w', 'w+', 'ab'])
def test_lock_creates_the_target_of_a_dangling_symlink(
    tmp_path: pathlib.Path,
    lock_mode: str,
) -> None:
    """A dangling symlink is followed too, so its target is created."""
    missing: pathlib.Path = tmp_path / 'elsewhere' / 'created.txt'
    missing.parent.mkdir()
    link: pathlib.Path = tmp_path / 'lock'
    link.symlink_to(missing)

    lock: portalocker.Lock[typing.Any] = portalocker.Lock(
        link,
        typing.cast('Mode', lock_mode),
        timeout=0,
    )
    with lock:
        assert missing.is_file()

    assert link.is_symlink()
    assert missing.is_file()


@posix_only
@pytest.mark.parametrize('lock_mode', ['r', 'r+', 'rb'])
def test_lock_reports_a_dangling_symlink_as_missing_in_read_modes(
    tmp_path: pathlib.Path,
    lock_mode: str,
) -> None:
    """A read mode creates nothing, so the missing target is the error.

    The type matters: an ``except FileNotFoundError`` around the acquire
    has to keep catching it.
    """
    link: pathlib.Path = tmp_path / 'lock'
    link.symlink_to(tmp_path / 'missing.txt')

    lock: portalocker.Lock[typing.Any] = portalocker.Lock(
        link,
        typing.cast('Mode', lock_mode),
        timeout=0,
    )
    with pytest.raises(FileNotFoundError) as info:
        lock.acquire()

    assert info.value.errno == errno.ENOENT
    assert lock.fh is None


@posix_only
@pytest.mark.parametrize('lock_class', [portalocker.Lock, portalocker.RLock])
@pytest.mark.parametrize('lock_mode', _LOCK_MODES)
def test_lock_accepts_a_file_with_a_second_hard_link(
    tmp_path: pathlib.Path,
    lock_class: type[portalocker.Lock[typing.Any]],
    lock_mode: str,
) -> None:
    """A file that has a second name locks like any other file.

    Hard-linked snapshot trees, package caches and deduplicated files
    all give a data file a link count above one.
    """
    path: pathlib.Path = tmp_path / 'data.txt'
    path.write_text('content')
    snapshot: pathlib.Path = tmp_path / 'data.txt.snapshot'
    os.link(path, snapshot)

    lock: portalocker.Lock[typing.Any] = lock_class(
        path,
        typing.cast('Mode', lock_mode),
        timeout=0,
    )
    fh: typing.IO[typing.Any] = lock.acquire()
    try:
        assert os.fstat(fh.fileno()).st_nlink == 2
    finally:
        lock.release()

    assert snapshot.read_text() == (
        '' if lock_mode.startswith('w') else 'content'
    )


@posix_only
def test_lock_keeps_working_when_its_file_gains_a_second_link(
    tmp_path: pathlib.Path,
) -> None:
    """A link somebody else adds to the lock file cannot deny the lock.

    Another user may link a file they can read into a directory of their
    own, and the owner of the lock cannot remove that link.
    """
    path: pathlib.Path = tmp_path / 'lock'
    lock: portalocker.RLock[typing.IO[str]] = portalocker.RLock(
        path,
        'a',
        timeout=0,
    )

    lock.acquire()
    os.link(path, tmp_path / 'foreign-link')
    lock.acquire()
    lock.release()
    lock.release()

    with lock as fh:
        assert os.fstat(fh.fileno()).st_nlink == 2


@posix_only
@pytest.mark.parametrize('lock_mode', ['a', 'r', 'rb', 'ab'])
def test_lock_accepts_a_device_at_the_lock_path(lock_mode: str) -> None:
    """A character device locks, here the null device.

    Locking a serial device or a tty for exclusive use is the same call.
    The truncating and the updating modes are left out because what a
    device makes of a truncate or a seek differs per platform.
    """
    lock: portalocker.Lock[typing.Any] = portalocker.Lock(
        os.devnull,
        typing.cast('Mode', lock_mode),
        timeout=0,
    )
    with lock as fh:
        assert fh.name == os.devnull
        assert stat.S_ISCHR(os.fstat(fh.fileno()).st_mode)


@posix_only
@pytest.mark.timeout(10)
def test_lock_opens_a_fifo_the_way_the_builtin_open_does(
    tmp_path: pathlib.Path,
) -> None:
    """A FIFO at the lock path reaches ``open`` and the platform lock.

    The test keeps the FIFO open itself, so the open cannot block.
    Whether the lock is then granted is up to the platform: Linux locks
    a FIFO and macOS reports that it cannot, as a `LockException`. A
    plain ``OSError`` here would mean the path was refused before the
    lock was tried. The updating modes fail inside ``open``, which
    cannot seek on a FIFO.
    """
    fifo: pathlib.Path = tmp_path / 'lock'
    os.mkfifo(fifo)
    keeper: int = os.open(fifo, os.O_RDWR)
    try:
        lock: portalocker.Lock[typing.IO[str]] = portalocker.Lock(
            fifo,
            'a',
            timeout=0,
        )
        with contextlib.suppress(exceptions.LockException):
            lock.acquire()
        lock.release()

        updating: portalocker.Lock[typing.IO[str]] = portalocker.Lock(
            fifo,
            'r+',
            timeout=0,
        )
        with pytest.raises(io.UnsupportedOperation):
            updating.acquire()
    finally:
        os.close(keeper)

    assert stat.S_ISFIFO(fifo.lstat().st_mode)


@posix_only
def test_temporary_file_lock_follows_a_symlink_at_its_path(
    tmp_path: pathlib.Path,
) -> None:
    """`TemporaryFileLock` follows the link and its mode ``w`` truncates.

    The target is emptied once the lock is held, and `release` removes
    the link while the target stays behind.
    """
    target: pathlib.Path = tmp_path / 'target.txt'
    target.write_text('content')
    link: pathlib.Path = tmp_path / 'lock'
    link.symlink_to(target)

    lock: portalocker.TemporaryFileLock = portalocker.TemporaryFileLock(
        link,
        timeout=0,
    )
    fh: typing.IO[str] = lock.acquire()
    try:
        assert os.path.samestat(os.fstat(fh.fileno()), target.stat())
        assert target.read_text() == ''
    finally:
        lock.release()

    assert not link.is_symlink()
    assert target.is_file()


@posix_only
def test_pidfilelock_follows_a_symlink_at_its_sidecar(
    tmp_path: pathlib.Path,
) -> None:
    """A ``<pidfile>.lock`` linked elsewhere takes the lock on its target.

    That is how several hosts exclude each other through a sidecar on a
    shared volume while each keeps its pid file local.
    """
    shared: pathlib.Path = tmp_path / 'shared.lock'
    shared.write_text('content')
    pid_path: pathlib.Path = tmp_path / 'daemon.pid'
    sidecar: pathlib.Path = tmp_path / 'daemon.pid.lock'
    sidecar.symlink_to(shared)
    lock: portalocker.PidFileLock = portalocker.PidFileLock(pid_path)

    lock.acquire()
    try:
        assert sidecar.is_symlink()
        assert lock.read_pid() == os.getpid()
        contender: portalocker.Lock[typing.IO[str]] = portalocker.Lock(
            shared,
            'a',
            timeout=0,
            fail_when_locked=True,
        )
        with pytest.raises(exceptions.AlreadyLocked):
            contender.acquire()
    finally:
        lock.release()

    assert not pid_path.exists()
    assert not sidecar.is_symlink()
    assert shared.read_text() == 'content'


@posix_only
def test_bounded_semaphore_follows_a_symlink_at_a_slot_path(
    tmp_path: pathlib.Path,
) -> None:
    """A slot path that is a symlink locks the link target."""
    target: pathlib.Path = tmp_path / 'target.txt'
    target.write_text('content')
    semaphore: portalocker.BoundedSemaphore = portalocker.BoundedSemaphore(
        1,
        name='linked',
        directory=str(tmp_path),
        timeout=0,
    )
    slot: pathlib.Path = pathlib.Path(semaphore.get_filenames()[0])
    slot.symlink_to(target)

    semaphore.acquire()
    try:
        contender: portalocker.Lock[typing.IO[str]] = portalocker.Lock(
            target,
            'a',
            timeout=0,
            fail_when_locked=True,
        )
        with pytest.raises(exceptions.AlreadyLocked):
            contender.acquire()
    finally:
        semaphore.release()

    assert target.read_text() == 'content'


def test_lock_creates_and_truncates_a_regular_file(
    tmp_path: pathlib.Path,
) -> None:
    """The ordinary case: mode ``w`` truncates, mode ``a`` creates."""
    path: pathlib.Path = tmp_path / 'lock'
    path.write_text('old content')

    with portalocker.Lock(path, 'w', timeout=0) as fh:
        fh.write('new')
    assert path.read_text() == 'new'

    with portalocker.Lock(tmp_path / 'fresh', 'a', timeout=0):
        pass
    assert (tmp_path / 'fresh').is_file()


@posix_only
def test_lock_created_file_mode_matches_builtin_open(
    tmp_path: pathlib.Path,
) -> None:
    """A lock file is created with 0o666 minus umask, like `open` does."""
    locked: pathlib.Path = tmp_path / 'lock'
    plain: pathlib.Path = tmp_path / 'plain'
    with portalocker.Lock(locked, 'a', timeout=0):
        pass
    with open(plain, 'a'):
        pass

    assert stat.S_IMODE(locked.stat().st_mode) == stat.S_IMODE(
        plain.stat().st_mode,
    )


@posix_only
def test_caller_opener_is_passed_to_open(tmp_path: pathlib.Path) -> None:
    """A caller-supplied ``opener`` reaches ``open`` and opens the path."""
    target: pathlib.Path = tmp_path / 'target.txt'
    target.write_text('content')
    link: pathlib.Path = tmp_path / 'lock'
    link.symlink_to(target)
    opened: list[str] = []

    def record(path: str, flags: int) -> int:
        opened.append(path)
        return os.open(path, flags, 0o666)

    with portalocker.Lock(link, 'a', timeout=0, opener=record):
        pass

    assert opened == [str(link)]


@posix_only
def test_explicit_opener_none_opens_like_the_default(
    tmp_path: pathlib.Path,
) -> None:
    """``opener=None`` is the builtin default and follows a symlink too."""
    target: pathlib.Path = tmp_path / 'target.txt'
    target.write_text('content')
    link: pathlib.Path = tmp_path / 'lock'
    link.symlink_to(target)

    lock: portalocker.Lock[typing.IO[str]] = portalocker.Lock(
        link,
        'a',
        timeout=0,
        opener=None,
    )
    with lock as fh:
        assert os.path.samestat(os.fstat(fh.fileno()), target.stat())

    assert target.read_text() == 'content'


@posix_only
def test_directory_at_lock_path_raises_is_a_directory_error(
    tmp_path: pathlib.Path,
) -> None:
    """A directory raises ``IsADirectoryError``, in read modes too."""
    lock: portalocker.Lock[typing.IO[str]] = portalocker.Lock(
        tmp_path,
        'r',
        timeout=0,
    )
    with pytest.raises(IsADirectoryError):
        lock.acquire()


# --- PidFileLock._read_pid ---------------------------------------------


@posix_only
@pytest.mark.timeout(5)
def test_read_pid_returns_none_for_fifo_without_blocking(
    tmp_path: pathlib.Path,
) -> None:
    """A FIFO at the pid path reads as unreadable, promptly."""
    pid_path: pathlib.Path = tmp_path / 'daemon.pid'
    os.mkfifo(pid_path)
    lock: portalocker.PidFileLock = portalocker.PidFileLock(pid_path)

    assert lock.read_pid() is None


def test_read_pid_returns_none_for_a_device() -> None:
    """A device at the pid path is refused before anything is read.

    The null device is the one non-regular file that opens on Windows
    as well, so this pins the regular-file check on every platform.
    """
    lock: portalocker.PidFileLock = portalocker.PidFileLock(os.devnull)

    pid, error = lock._read_pid()

    assert pid is None
    assert isinstance(error, OSError)
    assert error.errno == errno.EINVAL


@posix_only
@pytest.mark.parametrize('relative', [False, True])
def test_read_pid_follows_a_symlink_to_the_pid_file(
    tmp_path: pathlib.Path,
    relative: bool,
) -> None:
    """A pid path that is a symlink reads the pid file it points at.

    A status command reads ``/var/run/app.pid`` this way when that name
    is a link to the real pid file, as 4.4.2 did.
    """
    real: pathlib.Path = tmp_path / 'real.pid'
    real.write_text('123\n')
    link: pathlib.Path = tmp_path / 'daemon.pid'
    link.symlink_to(real.name if relative else real)
    lock: portalocker.PidFileLock = portalocker.PidFileLock(link)

    assert lock.read_pid() == 123
    assert link.is_symlink()


@posix_only
@pytest.mark.timeout(5)
def test_read_pid_returns_none_for_a_symlink_to_a_fifo(
    tmp_path: pathlib.Path,
) -> None:
    """Following a symlink does not bring the blocking FIFO read back."""
    fifo: pathlib.Path = tmp_path / 'fifo'
    os.mkfifo(fifo)
    link: pathlib.Path = tmp_path / 'daemon.pid'
    link.symlink_to(fifo)
    lock: portalocker.PidFileLock = portalocker.PidFileLock(link)

    pid, error = lock._read_pid()

    assert pid is None
    assert isinstance(error, OSError)
    assert error.errno == errno.EINVAL


@posix_only
def test_read_pid_returns_none_for_a_symlink_to_a_device(
    tmp_path: pathlib.Path,
) -> None:
    """A device behind a symlink is refused before anything is read."""
    link: pathlib.Path = tmp_path / 'daemon.pid'
    link.symlink_to(os.devnull)
    lock: portalocker.PidFileLock = portalocker.PidFileLock(link)

    pid, error = lock._read_pid()

    assert pid is None
    assert isinstance(error, OSError)
    assert error.errno == errno.EINVAL


@posix_only
def test_read_pid_returns_none_for_a_dangling_symlink(
    tmp_path: pathlib.Path,
) -> None:
    """A link to nothing reads as a missing pid file."""
    link: pathlib.Path = tmp_path / 'daemon.pid'
    link.symlink_to(tmp_path / 'missing.pid')
    lock: portalocker.PidFileLock = portalocker.PidFileLock(link)

    pid, error = lock._read_pid()

    assert pid is None
    assert isinstance(error, FileNotFoundError)


def test_read_pid_bounds_the_read(tmp_path: pathlib.Path) -> None:
    """Content past the bound is junk, read only up to the bound."""
    pid_path: pathlib.Path = tmp_path / 'daemon.pid'
    pid_path.write_bytes(b'1' * 21 + b'\n' + b'x' * 10_000)
    lock: portalocker.PidFileLock = portalocker.PidFileLock(pid_path)

    assert lock.read_pid() is None

    pid_path.write_bytes(b'4242\n')
    assert lock.read_pid() == 4242


@posix_only
def test_read_pid_returns_none_for_a_directory(tmp_path: pathlib.Path) -> None:
    """A directory at the pid path is unreadable, with an EINVAL error."""
    lock: portalocker.PidFileLock = portalocker.PidFileLock(tmp_path)

    pid, error = lock._read_pid()

    assert pid is None
    assert isinstance(error, OSError)
    assert error.errno == errno.EINVAL


def test_read_pid_rejects_more_than_twenty_digits(
    tmp_path: pathlib.Path,
) -> None:
    """Twenty-one digits are junk even though they fit the read bound."""
    pid_path: pathlib.Path = tmp_path / 'daemon.pid'
    pid_path.write_bytes(b'1' * 21)
    lock: portalocker.PidFileLock = portalocker.PidFileLock(pid_path)

    assert lock.read_pid() is None


# --- PidFileLock._write_pid ---------------------------------------------


@posix_only
def test_write_pid_uses_exclusive_random_temp_name(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A planted entry at the only temp name the helper can pick is refused.

    With `os.urandom` pinned the helper has exactly one candidate name.
    A symlink pre-placed there must make the acquire fail without the
    symlink target being written to and without a pid file appearing.
    """
    monkeypatch.setattr(os, 'urandom', lambda n: b'\x42' * n)
    pid_path: pathlib.Path = tmp_path / 'daemon.pid'
    target: pathlib.Path = tmp_path / 'target.txt'
    target.write_text('precious')
    planted: pathlib.Path = tmp_path / f'.portalocker.{"42" * 8}.tmp'
    planted.symlink_to(target)
    lock: portalocker.PidFileLock = portalocker.PidFileLock(pid_path)

    with pytest.raises(OSError):
        lock.acquire()

    assert target.read_text() == 'precious'
    assert not pid_path.exists()
    assert planted.is_symlink()
    assert lock.read_pid() is None


def test_write_pid_leaves_no_predictable_temp_file(
    tmp_path: pathlib.Path,
) -> None:
    """The old ``<filename>.<pid>.tmp`` name is never used any more."""
    pid_path: pathlib.Path = tmp_path / 'daemon.pid'
    seen: list[str] = []
    original_replace: typing.Callable[..., None] = os.replace

    def record(src: typing.Any, dst: typing.Any, **kwargs: typing.Any) -> None:
        seen.append(os.fspath(src))
        original_replace(src, dst, **kwargs)

    lock: portalocker.PidFileLock = portalocker.PidFileLock(pid_path)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, 'replace', record)
        with lock.fail_closed():
            assert lock.read_pid() == os.getpid()

    assert seen
    assert all(
        pathlib.Path(name).name.startswith('.portalocker.') for name in seen
    )
    assert not list(tmp_path.glob('*.tmp'))
    assert not list(tmp_path.glob('.portalocker.*'))


@posix_only
@pytest.mark.parametrize('planted_at', ['predictable-temp', 'pid-path'])
def test_write_pid_never_writes_through_a_planted_symlink(
    tmp_path: pathlib.Path,
    planted_at: str,
) -> None:
    """A symlink at a name the pid write is known to use is not followed.

    Two names were written through before: ``<filename>.<pid>.tmp``
    from 4.2.0 on, and the pid path itself up to 4.1.0. The acquire
    succeeds, the pid file is a regular file holding this pid, and the
    symlink target keeps its content.
    """
    pid_path: pathlib.Path = tmp_path / 'daemon.pid'
    target: pathlib.Path = tmp_path / 'target.txt'
    target.write_text('precious')
    planted: pathlib.Path = pid_path
    if planted_at == 'predictable-temp':
        planted = tmp_path / f'daemon.pid.{os.getpid()}.tmp'
    planted.symlink_to(target)
    lock: portalocker.PidFileLock = portalocker.PidFileLock(pid_path)

    lock.acquire()
    try:
        assert not pid_path.is_symlink()
        assert pid_path.read_text() == str(os.getpid())
        assert target.read_text() == 'precious'
    finally:
        lock.release()

    assert target.read_text() == 'precious'
