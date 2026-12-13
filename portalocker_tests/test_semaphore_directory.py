"""The default semaphore directory is private to the user."""

from __future__ import annotations

import copy
import errno
import os
import pathlib
import pickle
import stat
import tempfile
import typing

import pytest

import portalocker
from portalocker import utils

posix_only = pytest.mark.skipif(
    os.name != 'posix', reason='ownership and modes are POSIX concepts'
)


@pytest.fixture
def temp_root(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> pathlib.Path:
    """Point the system temporary directory at a fresh tree."""
    monkeypatch.setattr(tempfile, 'gettempdir', lambda: str(tmp_path))
    return tmp_path


def _expected_default(root: pathlib.Path) -> pathlib.Path:
    return root / f'portalocker-{os.getuid()}'


@posix_only
@pytest.mark.parametrize(
    'factory',
    [
        lambda: portalocker.NamedBoundedSemaphore(1, name='spam', timeout=0),
        lambda: portalocker.BoundedSemaphore(1, name='spam', timeout=0),
    ],
    ids=['named', 'plain'],
)
def test_default_directory_is_private_per_user(
    temp_root: pathlib.Path,
    factory: typing.Callable[[], portalocker.BoundedSemaphore],
) -> None:
    """The slots live in a 0700 directory owned by the current user."""
    semaphore: portalocker.BoundedSemaphore = factory()
    expected: pathlib.Path = _expected_default(temp_root)

    assert semaphore.directory == str(expected)
    assert not expected.exists()
    with semaphore:
        entry: os.stat_result = os.lstat(expected)
        assert stat.S_ISDIR(entry.st_mode)
        assert stat.S_IMODE(entry.st_mode) == 0o700
        assert entry.st_uid == os.getuid()
        assert (expected / 'spam.00.lock').is_file()


@posix_only
def test_default_directory_refuses_a_planted_symlink(
    temp_root: pathlib.Path,
) -> None:
    """A symlink at the default path is refused, not followed."""
    elsewhere: pathlib.Path = temp_root / 'elsewhere'
    elsewhere.mkdir()
    _expected_default(temp_root).symlink_to(elsewhere)
    semaphore: portalocker.NamedBoundedSemaphore = (
        portalocker.NamedBoundedSemaphore(1, name='spam', timeout=0)
    )

    with pytest.raises(OSError) as info:
        semaphore.acquire()

    assert info.value.errno == errno.ENOTDIR
    assert not list(elsewhere.iterdir())
    assert semaphore.lock is None


@posix_only
def test_default_directory_refuses_a_foreign_owner(
    temp_root: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A directory another user planted at the default path is refused."""
    _expected_default(temp_root).mkdir(mode=0o700)
    semaphore: portalocker.NamedBoundedSemaphore = (
        portalocker.NamedBoundedSemaphore(1, name='spam', timeout=0)
    )
    real_uid: int = os.getuid()
    monkeypatch.setattr(os, 'getuid', lambda: real_uid + 1)

    with pytest.raises(PermissionError):
        semaphore.acquire()

    assert semaphore.lock is None


@posix_only
def test_default_directory_mode_is_tightened(temp_root: pathlib.Path) -> None:
    """An own directory left open to others is closed before use."""
    expected: pathlib.Path = _expected_default(temp_root)
    expected.mkdir(mode=0o755)
    os.chmod(expected, 0o755)
    semaphore: portalocker.NamedBoundedSemaphore = (
        portalocker.NamedBoundedSemaphore(1, name='spam', timeout=0)
    )

    with semaphore:
        assert stat.S_IMODE(os.lstat(expected).st_mode) == 0o700


@posix_only
def test_explicit_directory_is_left_alone(temp_root: pathlib.Path) -> None:
    """An explicit directory is used as given, mode and all."""
    shared: pathlib.Path = temp_root / 'shared'
    shared.mkdir(mode=0o755)
    os.chmod(shared, 0o755)
    semaphore: portalocker.NamedBoundedSemaphore = (
        portalocker.NamedBoundedSemaphore(
            1, name='spam', directory=str(shared), timeout=0
        )
    )

    with semaphore:
        assert (shared / 'spam.00.lock').is_file()
    assert stat.S_IMODE(os.lstat(shared).st_mode) == 0o755
    assert not _expected_default(temp_root).exists()


def test_default_directory_on_windows_is_the_temp_dir(
    temp_root: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows temp dirs are per user already, so they stay the default."""
    monkeypatch.setattr(os, 'name', 'nt')

    assert utils._default_semaphore_directory() == str(temp_root)
    utils._ensure_private_directory(str(temp_root))
    assert not list(temp_root.glob('portalocker-*'))


@posix_only
def test_default_directory_survives_pickling(temp_root: pathlib.Path) -> None:
    """A transferred semaphore keeps using the private default."""
    semaphore: portalocker.NamedBoundedSemaphore = (
        portalocker.NamedBoundedSemaphore(1, name='spam', timeout=0)
    )
    twin: portalocker.NamedBoundedSemaphore = pickle.loads(  # noqa: S301
        pickle.dumps(semaphore)
    )

    assert twin.directory == semaphore.directory
    with twin:
        assert (_expected_default(temp_root) / 'spam.00.lock').is_file()


class _PinnedDirectorySemaphore(portalocker.NamedBoundedSemaphore):
    """Pins its lock directory after the base constructor ran."""

    def __init__(self, maximum: int, name: str, lock_dir: str) -> None:
        super().__init__(maximum, name, timeout=0)
        self.directory = lock_dir


def _assigned(directory: str) -> portalocker.BoundedSemaphore:
    semaphore: portalocker.NamedBoundedSemaphore = (
        portalocker.NamedBoundedSemaphore(1, name='spam', timeout=0)
    )
    semaphore.directory = directory
    return semaphore


def _pinned(directory: str) -> portalocker.BoundedSemaphore:
    return _PinnedDirectorySemaphore(1, 'spam', directory)


def _transfer(
    semaphore: portalocker.BoundedSemaphore, method: str
) -> portalocker.BoundedSemaphore:
    """Return a twin made by pickle, ``copy.copy`` or ``copy.deepcopy``."""
    if method == 'pickle':
        # The bytes come from the line itself, nothing untrusted is loaded.
        return typing.cast(
            'portalocker.BoundedSemaphore',
            pickle.loads(pickle.dumps(semaphore)),  # noqa: S301
        )
    if method == 'copy':
        return copy.copy(semaphore)
    return copy.deepcopy(semaphore)


#: The two ways working code sets a directory after construction.
reassigned = pytest.mark.parametrize(
    'factory', [_assigned, _pinned], ids=['attribute', 'subclass']
)


@posix_only
@reassigned
def test_directory_set_after_construction_keeps_its_mode(
    temp_root: pathlib.Path,
    factory: typing.Callable[[str], portalocker.BoundedSemaphore],
) -> None:
    """A directory the caller set afterwards is theirs, group access too.

    4.4.2 used whatever ``directory`` held at acquire time. The private
    treatment is for the default this library picked and nothing else.
    """
    shared: pathlib.Path = temp_root / 'shared'
    shared.mkdir()
    os.chmod(shared, 0o775)
    semaphore: portalocker.BoundedSemaphore = factory(str(shared))

    with semaphore:
        assert (shared / 'spam.00.lock').is_file()

    assert stat.S_IMODE(os.lstat(shared).st_mode) == 0o775
    assert not _expected_default(temp_root).exists()


@posix_only
@reassigned
def test_directory_set_after_construction_may_be_a_symlink(
    temp_root: pathlib.Path,
    factory: typing.Callable[[str], portalocker.BoundedSemaphore],
) -> None:
    """A symlink to the real lock directory is followed, as on 4.4.2."""
    shared: pathlib.Path = temp_root / 'shared'
    shared.mkdir()
    link: pathlib.Path = temp_root / 'link'
    link.symlink_to(shared)
    semaphore: portalocker.BoundedSemaphore = factory(str(link))

    with semaphore:
        assert (shared / 'spam.00.lock').is_file()


@posix_only
@reassigned
def test_missing_directory_set_after_construction_is_not_created(
    temp_root: pathlib.Path,
    factory: typing.Callable[[str], portalocker.BoundedSemaphore],
) -> None:
    """Only the default is created, a missing one of the caller raises."""
    missing: pathlib.Path = temp_root / 'missing'
    semaphore: portalocker.BoundedSemaphore = factory(str(missing))

    with pytest.raises(FileNotFoundError):
        semaphore.acquire()

    assert not missing.exists()
    assert semaphore.lock is None


@posix_only
@pytest.mark.parametrize('relative', ['', '.'])
def test_relative_directory_set_after_construction_is_the_working_directory(
    temp_root: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    relative: str,
) -> None:
    """``''`` and ``'.'`` mean the working directory, which keeps its mode."""
    project: pathlib.Path = temp_root / 'project'
    project.mkdir()
    os.chmod(project, 0o755)
    monkeypatch.chdir(project)
    semaphore: portalocker.BoundedSemaphore = _assigned(relative)

    with semaphore:
        assert (project / 'spam.00.lock').is_file()

    assert stat.S_IMODE(os.lstat(project).st_mode) == 0o755


@posix_only
def test_default_assigned_back_is_private_again(
    temp_root: pathlib.Path,
) -> None:
    """The decision is made at acquire time, from what ``directory`` holds."""
    expected: pathlib.Path = _expected_default(temp_root)
    semaphore: portalocker.BoundedSemaphore = _assigned(str(temp_root))
    semaphore.directory = str(expected)

    with semaphore:
        assert stat.S_IMODE(os.lstat(expected).st_mode) == 0o700
        assert (expected / 'spam.00.lock').is_file()


@posix_only
@pytest.mark.parametrize('method', ['pickle', 'copy', 'deepcopy'])
def test_directory_set_after_construction_survives_a_transfer(
    temp_root: pathlib.Path, method: str
) -> None:
    """A twin keeps the caller's directory and leaves it alone as well."""
    shared: pathlib.Path = temp_root / 'shared'
    shared.mkdir()
    os.chmod(shared, 0o775)
    twin: portalocker.BoundedSemaphore = _transfer(
        _assigned(str(shared)), method
    )

    with twin:
        assert (shared / 'spam.00.lock').is_file()

    assert stat.S_IMODE(os.lstat(shared).st_mode) == 0o775
    assert not _expected_default(temp_root).exists()


@posix_only
@pytest.mark.parametrize('method', ['pickle', 'copy', 'deepcopy'])
def test_twin_of_a_default_semaphore_takes_a_directory_of_its_own(
    temp_root: pathlib.Path, method: str
) -> None:
    """Assigning a directory to the twin of a default semaphore is honoured."""
    shared: pathlib.Path = temp_root / 'shared'
    shared.mkdir()
    os.chmod(shared, 0o775)
    twin: portalocker.BoundedSemaphore = _transfer(
        portalocker.NamedBoundedSemaphore(1, name='spam', timeout=0), method
    )
    twin.directory = str(shared)

    with twin:
        assert (shared / 'spam.00.lock').is_file()

    assert stat.S_IMODE(os.lstat(shared).st_mode) == 0o775
    assert not _expected_default(temp_root).exists()


class _ReduceSemaphore(portalocker.NamedBoundedSemaphore):
    """Rebuilds through the constructor from ``__reduce__``."""

    def __reduce__(self) -> tuple[typing.Any, ...]:
        return (
            type(self),
            (self.maximum, self.name, self.filename_pattern, self.directory),
        )


class _CopySemaphore(portalocker.NamedBoundedSemaphore):
    """Rebuilds through the constructor from ``__copy__``."""

    def __copy__(self) -> _CopySemaphore:
        return type(self)(
            self.maximum, self.name, self.filename_pattern, self.directory
        )


class _StatePairSemaphore(portalocker.NamedBoundedSemaphore):
    """Ships three fields and rebuilds through the constructor."""

    def __getstate__(self) -> dict[str, typing.Any]:
        return {
            'maximum': self.maximum,
            'name': self.name,
            'directory': self.directory,
        }

    def __setstate__(self, state: dict[str, typing.Any]) -> None:
        portalocker.NamedBoundedSemaphore.__init__(
            self,
            state['maximum'],
            state['name'],
            directory=state['directory'],
        )


@posix_only
@pytest.mark.parametrize(
    ('cls', 'method'),
    [
        (_ReduceSemaphore, 'copy'),
        (_ReduceSemaphore, 'deepcopy'),
        (_ReduceSemaphore, 'pickle'),
        (_CopySemaphore, 'copy'),
        (_StatePairSemaphore, 'copy'),
        (_StatePairSemaphore, 'deepcopy'),
        (_StatePairSemaphore, 'pickle'),
    ],
)
def test_twin_rebuilt_through_the_constructor_acquires_on_the_default(
    temp_root: pathlib.Path,
    cls: type[portalocker.NamedBoundedSemaphore],
    method: str,
) -> None:
    """A twin that got the default as its ``directory`` argument acquires.

    Such a subclass hands ``self.directory`` back to the constructor. On
    4.4.2 that was the temporary directory, which exists. The private
    default exists only once somebody acquired, so whoever names it gets
    it created like the default itself.
    """
    expected: pathlib.Path = _expected_default(temp_root)
    twin: portalocker.BoundedSemaphore = _transfer(cls(1, 'spam'), method)

    assert twin.directory == str(expected)
    assert not expected.exists()
    with twin:
        assert stat.S_IMODE(os.lstat(expected).st_mode) == 0o700
        assert (expected / 'spam.00.lock').is_file()


def _named_default(root: pathlib.Path) -> portalocker.BoundedSemaphore:
    """Return a semaphore that was handed the default path explicitly."""
    return portalocker.NamedBoundedSemaphore(
        1, name='spam', directory=str(_expected_default(root)), timeout=0
    )


@posix_only
@pytest.mark.parametrize(
    'existing_mode', [None, 0o755], ids=['missing', 'open-to-others']
)
def test_default_path_passed_explicitly_is_private(
    temp_root: pathlib.Path, existing_mode: int | None
) -> None:
    """The library's own directory is private whoever names it."""
    expected: pathlib.Path = _expected_default(temp_root)
    if existing_mode is not None:
        expected.mkdir()
        os.chmod(expected, existing_mode)

    with _named_default(temp_root):
        entry: os.stat_result = os.lstat(expected)
        assert stat.S_ISDIR(entry.st_mode)
        assert stat.S_IMODE(entry.st_mode) == 0o700
        assert (expected / 'spam.00.lock').is_file()


@posix_only
def test_default_path_passed_explicitly_refuses_a_planted_symlink(
    temp_root: pathlib.Path,
) -> None:
    """A symlink at the default path is refused for an explicit path too."""
    elsewhere: pathlib.Path = temp_root / 'elsewhere'
    elsewhere.mkdir()
    _expected_default(temp_root).symlink_to(elsewhere)
    semaphore: portalocker.BoundedSemaphore = _named_default(temp_root)

    with pytest.raises(OSError) as info:
        semaphore.acquire()

    assert info.value.errno == errno.ENOTDIR
    assert not list(elsewhere.iterdir())
    assert semaphore.lock is None


@posix_only
def test_default_path_passed_explicitly_refuses_a_foreign_owner(
    temp_root: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A default directory that another user owns is refused as well."""
    real_uid: int = os.getuid()
    monkeypatch.setattr(os, 'getuid', lambda: real_uid + 1)
    # The directory carries the patched uid in its name and the real
    # one as its owner.
    _expected_default(temp_root).mkdir(mode=0o700)
    semaphore: portalocker.BoundedSemaphore = _named_default(temp_root)

    with pytest.raises(PermissionError):
        semaphore.acquire()

    assert semaphore.lock is None


@posix_only
def test_default_of_the_constructor_survives_a_changed_temp_dir(
    temp_root: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default a semaphore computed stays private when tempdir moves."""
    expected: pathlib.Path = _expected_default(temp_root)
    semaphore: portalocker.NamedBoundedSemaphore = (
        portalocker.NamedBoundedSemaphore(1, name='spam', timeout=0)
    )
    elsewhere: pathlib.Path = temp_root / 'elsewhere'
    elsewhere.mkdir()
    monkeypatch.setattr(tempfile, 'gettempdir', lambda: str(elsewhere))

    with semaphore:
        assert stat.S_IMODE(os.lstat(expected).st_mode) == 0o700
        assert (expected / 'spam.00.lock').is_file()

    assert not list(elsewhere.iterdir())
