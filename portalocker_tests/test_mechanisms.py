import typing

import pytest

import portalocker
from portalocker import LockFlags
from portalocker_tests.conftest import LOCKERS


# @pytest.mark.skipif(
#     os.name == 'nt',
#     reason='Locking on Windows requires a file object',
# )
@pytest.mark.parametrize('locker', LOCKERS, indirect=True)
def test_lock_fileno(tmpdir, locker):
    """Test that locking using fileno() works as expected."""
    tmpfile = tmpdir.join('test_lock_fileno.lock')
    with open(tmpfile, 'a+') as a, open(tmpfile, 'a+') as b:
        # Lock shared non-blocking
        flags = LockFlags.SHARED | LockFlags.NON_BLOCKING

        # First lock file a
        portalocker.lock(a, flags)

        # Now see if we can lock using fileno()
        portalocker.lock(b.fileno(), flags)


@pytest.mark.parametrize('locker', LOCKERS, indirect=True)
def test_locker_mechanism(tmpdir, locker):
    """Can we switch the locking mechanism?"""
    tmpfile = tmpdir.join('test_locker_mechanism.lock')
    # We can test for flock vs lockf based on their different behaviour re.
    # locking the same file.
    with portalocker.Lock(tmpfile, 'a+', flags=LockFlags.EXCLUSIVE):
        # If we have lockf(), we cannot get another lock on the same file.
        lockf: typing.Callable[..., typing.Any] | None
        try:
            import fcntl

            lockf = fcntl.lockf
        except ImportError:
            lockf = None

        if lockf is not None and locker is lockf:
            # Released again, so the handle is closed here instead of by
            # the garbage collector, which on PyPy runs during a later
            # test and fails that one with a ResourceWarning.
            second: portalocker.Lock = portalocker.Lock(
                tmpfile,
                'r+',
                flags=LockFlags.EXCLUSIVE | LockFlags.NON_BLOCKING,
            )
            second.acquire(timeout=0.1)
            second.release()
        # But with other lock methods we can't
        else:
            with pytest.raises(portalocker.LockException):
                portalocker.Lock(
                    tmpfile,
                    'r+',
                    flags=LockFlags.EXCLUSIVE | LockFlags.NON_BLOCKING,
                ).acquire(timeout=0.1)
