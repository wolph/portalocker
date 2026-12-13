"""Tests for version discovery logic in portalocker.__about__.

These tests verify that the runtime version is resolved from
importlib.metadata when available, and that it falls back to parsing the
pyproject.toml when metadata is unavailable. They also validate the
parser for pyproject.
"""

import importlib
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

import portalocker


@pytest.fixture()
def reload_about(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Callable[[], None]]:
    """Return a function to reload portalocker.__about__ cleanly.

    The module is reloaded once more at teardown, after the test's
    patches are undone, so a ``__version__`` computed under a patch
    does not leak into later tests that read the real version.

    Yields:
        A function to call which reloads portalocker.__about__.
    """
    import portalocker.__about__ as about

    def _reload() -> None:
        importlib.reload(about)

    yield _reload
    monkeypatch.undo()
    importlib.reload(about)


def test_get_version_prefers_importlib_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """get_version should prefer importlib metadata, when available."""
    import portalocker.__about__ as about

    # Patch the version function via string path to avoid mypy export checks
    monkeypatch.setattr(
        'portalocker.__about__.importlib_metadata.version',
        lambda _name: '9.9.9',
        raising=True,
    )

    assert about.get_version() == '9.9.9'


def test_get_version_fallback_pyproject(
    monkeypatch: pytest.MonkeyPatch,
    reload_about: Callable[[], None],
    tmp_path: Path,
) -> None:
    """get_version should fall back to reading pyproject.toml.

    This test patches importlib's metadata.version to raise and points
    the package's resolved location at a temporary tree whose
    ``pyproject.toml`` names this package with a specific version. It
    then verifies both get_version() and module import-time __version__
    resolve to the expected fallback version through the real bounded
    reader.
    """
    import portalocker.__about__ as about

    def _raise(_: str) -> str:
        raise RuntimeError('not installed')

    # Patch upstream importlib.metadata so the module alias picks it up
    monkeypatch.setattr('importlib.metadata.version', _raise, raising=True)

    (tmp_path / 'pyproject.toml').write_text(
        "[project]\nname = 'portalocker'\nversion = '1.2.3'\n",
        encoding='utf-8',
    )
    fake_location: Path = tmp_path / 'portalocker' / '__about__.py'
    monkeypatch.setattr(
        Path, 'resolve', lambda _self, strict=False: fake_location
    )

    # get_version should now read the fallback version
    assert about.get_version() == '1.2.3'

    # Reload the module so __version__ is recomputed at import time
    reload_about()
    import portalocker.__about__ as about2

    assert about2.__version__ == '1.2.3'


def test_read_pyproject_version_parses_value(tmp_path: Path) -> None:
    """_read_pyproject_version must parse [project].version value."""
    toml = "[project]\nname = 'portalocker'\nversion = '4.5.6'\n"
    path = tmp_path / 'pyproject.toml'
    path.write_text(toml, encoding='utf-8')

    import portalocker.__about__ as about

    assert about._read_pyproject_version(path) == '4.5.6'


def test_dunder_version_is_string() -> None:
    """portalocker.__version__ should be a non-empty string."""
    assert isinstance(portalocker.__version__, str)
    assert len(portalocker.__version__) > 0


def test_read_pyproject_version_returns_none_when_unreadable(
    tmp_path: Path,
) -> None:
    """An unreadable pyproject file must yield ``None``, not an error.

    Version discovery is best-effort: a source tree without a readable
    ``pyproject.toml`` (here simply a path that does not exist) makes
    ``_read_pyproject_version`` swallow the read failure and report
    ``None`` so ``get_version`` can fall through to its last-resort
    default.
    """
    import portalocker.__about__ as about

    assert about._read_pyproject_version(tmp_path / 'missing.toml') is None


def test_get_version_last_resort_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no metadata and no pyproject, ``get_version`` returns 0.0.0.

    Both discovery mechanisms failing at once (no installed
    distribution, no parseable pyproject) still must produce a version
    string rather than an exception at import time.
    """
    import portalocker.__about__ as about

    def _raise(_: str) -> str:
        raise RuntimeError('not installed')

    monkeypatch.setattr('importlib.metadata.version', _raise, raising=True)
    monkeypatch.setattr(
        about, '_read_pyproject_version', lambda _path: None, raising=True
    )

    assert about.get_version() == '0.0.0'


def test_read_pyproject_version_is_bounded_and_linear(tmp_path: Path) -> None:
    """A huge file of ``[project]`` headers must not take quadratic time.

    The old lazy multiline regex re-scanned the rest of the file from
    every header, so a planted 1 MiB file above the package stalled the
    import. The parser now reads a bounded prefix and scans it once.
    """
    import portalocker.__about__ as about

    path = tmp_path / 'pyproject.toml'
    path.write_text('[project]\n' * (1024 * 1024 // 10), encoding='utf-8')

    started = time.perf_counter()
    assert about._read_pyproject_version(path) is None
    assert time.perf_counter() - started < 1.0


def test_read_pyproject_version_ignores_other_tables(tmp_path: Path) -> None:
    """A ``version`` under another table is not the project version."""
    import portalocker.__about__ as about

    path = tmp_path / 'pyproject.toml'
    path.write_text(
        "[tool.something]\nversion = '9.9.9'\n"
        "[project]\nname = 'portalocker'\n",
        encoding='utf-8',
    )

    assert about._read_pyproject_version(path) is None


def test_read_pyproject_version_requires_the_portalocker_name(
    tmp_path: Path,
) -> None:
    """Another project's ``pyproject.toml`` above the package is ignored."""
    import portalocker.__about__ as about

    path = tmp_path / 'pyproject.toml'
    path.write_text(
        "[project]\nname = 'somethingelse'\nversion = '9.9.9'\n",
        encoding='utf-8',
    )

    assert about._read_pyproject_version(path) is None


def test_read_pyproject_version_reads_the_real_pyproject() -> None:
    """The repository's own file still resolves, name check included."""
    import portalocker.__about__ as about

    root = Path(about.__file__).resolve().parent.parent
    assert about._read_pyproject_version(root / 'pyproject.toml') == (
        portalocker.__version__
    )


def test_read_prefix_returns_none_for_a_directory(tmp_path: Path) -> None:
    """A directory (not a regular file) reads as nothing."""
    import portalocker.__about__ as about

    assert about._read_prefix(tmp_path, 10) is None


def test_read_prefix_returns_none_for_a_device() -> None:
    """A device opens on every platform and still reads as nothing.

    Windows refuses to open a directory, so the directory test above
    never reaches the regular-file check there. The null device does.
    """
    import os

    import portalocker.__about__ as about

    assert about._read_prefix(Path(os.devnull), 10) is None


def test_read_prefix_returns_none_when_the_read_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read error after the open is swallowed like an open error."""
    import os

    import portalocker.__about__ as about

    path = tmp_path / 'pyproject.toml'
    path.write_text("[project]\nname = 'portalocker'\n", encoding='utf-8')

    def failing_read(_fd: int, _limit: int) -> bytes:
        raise OSError('read failed')

    monkeypatch.setattr(os, 'read', failing_read)

    assert about._read_prefix(path, 10) is None


def test_read_pyproject_version_ignores_an_unquoted_version(
    tmp_path: Path,
) -> None:
    """Only a quoted TOML string is a version."""
    import portalocker.__about__ as about

    path = tmp_path / 'pyproject.toml'
    path.write_text(
        "[project]\nname = 'portalocker'\nversion = 1.2\n",
        encoding='utf-8',
    )

    assert about._read_pyproject_version(path) is None


@pytest.mark.parametrize(
    ('toml', 'expected'),
    [
        ("[project]\nname = 'portalocker'\nversion = '9.9.9' # c\n", '9.9.9'),
        ('[project]\nname = "portalocker"\nversion = """9.9.9"""\n', None),
        ("[project]\nname = 'portalocker'\nversion = ''\n", None),
        ("[project]\nname = 'Portalocker'\nversion = '9.9.9'\n", '9.9.9'),
        ("[project]\nname = 'porta_locker'\nversion = '9.9.9'\n", None),
        ("[project]\nname = 'portalocker'\nversion = '9.9.9\n", None),
        ("[project]\nversion = '9.9.9'\n", None),
        ("[project]\nname = 'portalocker'\nversion = '9.9.9' x\n", None),
    ],
    ids=[
        'trailing-comment',
        'triple-quoted',
        'empty',
        'case-insensitive-name',
        'other-normalised-name',
        'mismatched-quotes',
        'no-name',
        'trailing-junk',
    ],
)
def test_read_pyproject_version_toml_edge_cases(
    tmp_path: Path, toml: str, expected: str | None
) -> None:
    """Valid TOML shapes read as TOML would, invalid ones as nothing."""
    import portalocker.__about__ as about

    path = tmp_path / 'pyproject.toml'
    path.write_text(toml, encoding='utf-8')

    assert about._read_pyproject_version(path) == expected


_NAME: str = 'name = "portalocker"\n'
_VERSION: str = 'version = "9.9.9"\n'


@pytest.mark.parametrize(
    ('toml', 'expected'),
    [
        (f'[project] # metadata\n{_NAME}{_VERSION}', '9.9.9'),
        (f'[project]# metadata\n{_NAME}{_VERSION}', '9.9.9'),
        (f'[project]\n{_NAME}m = [\n[1, 2],\n[3, 4],\n]\n{_VERSION}', '9.9.9'),
        (f'[project]\n{_NAME}m = [\n  [1],\n  ["a"]\n]\n{_VERSION}', '9.9.9'),
        (f'[project]\n{_NAME}m = [[\n[1],\n],\n[2]]\n{_VERSION}', '9.9.9'),
        (f'[project]\n{_NAME}a = [\n{{n = "x"}},\n]\n{_VERSION}', '9.9.9'),
        (f'[project]\n{_NAME}d = [\n"a[b", # ]\n]\n{_VERSION}', '9.9.9'),
        (f'[project]\n{_NAME}d = [\n\'a]#\', "\\"]"\n]\n{_VERSION}', '9.9.9'),
        (f'[project]\n{_NAME}d = "it\'s [beta"\n{_VERSION}', '9.9.9'),
        (f'[project]\n{_NAME}d = ]\n{_VERSION}', '9.9.9'),
        (f'[project]\n{_NAME}d = "[\n{_VERSION}', '9.9.9'),
        (f'[project]\n{_NAME}d = """\nsome [text\n"""\n{_VERSION}', '9.9.9'),
        (f"[project]\n{_NAME}d = '''\n[tool.x]\n'''\n{_VERSION}", '9.9.9'),
        (f'[project]\n{_NAME}d = """\n\\"""\n[x]\n"""\n{_VERSION}', '9.9.9'),
        (f'[project]\n{_NAME}d = ["""a"""", 1]\n{_VERSION}', '9.9.9'),
        (f'[project]\n{_NAME}d = """[""" # [\n{_VERSION}', '9.9.9'),
        (
            f'[project]\n{_NAME}d = """\nversion = "1"\n"""\n{_VERSION}',
            '9.9.9',
        ),
        (f'[project]\n{_NAME}m = [\n[1],\n]\n[tool.x]\n{_VERSION}', None),
        (f'[project]\n{_NAME}d = """\n"""\n[tool.x]\n{_VERSION}', None),
        (f'[tool.x]\nd = """\n[project]\n{_NAME}{_VERSION}"""\n', None),
        (f'[ project ]\n{_NAME}{_VERSION}', None),
        (f'[[project]]\n{_NAME}{_VERSION}', None),
        (f'[project] junk\n{_NAME}{_VERSION}', None),
    ],
    ids=[
        'header-comment',
        'header-comment-no-space',
        'array-of-arrays',
        'array-of-arrays-no-trailing-comma',
        'nested-array-closing-on-one-line',
        'array-of-inline-tables',
        'bracket-in-string-and-comment',
        'bracket-in-literal-and-escaped-quote',
        'apostrophe-in-basic-string',
        'stray-closing-bracket',
        'unterminated-string',
        'multi-line-string-unmatched-bracket',
        'multi-line-literal-header-lookalike',
        'multi-line-string-escaped-delimiter',
        'multi-line-string-ending-in-a-quote',
        'multi-line-string-on-one-line',
        'multi-line-string-version-lookalike',
        'table-after-array-ends-project',
        'table-after-multi-line-string-ends-project',
        'project-lookalike-inside-multi-line-string',
        'header-with-inner-spaces',
        'array-of-tables-header',
        'header-trailing-junk',
    ],
)
def test_read_pyproject_version_follows_multi_line_values(
    tmp_path: Path, toml: str, expected: str | None
) -> None:
    """A line inside a multi-line value is not a table header.

    4.4.2 found the version behind a ``[project] # comment`` header and
    behind an array whose continuation lines start with ``[``. Only a
    line that starts with ``[`` outside every array, inline table and
    multi-line string opens a table, and with it ends ``[project]``.
    """
    import portalocker.__about__ as about

    path: Path = tmp_path / 'pyproject.toml'
    path.write_text(toml, encoding='utf-8')

    assert about._read_pyproject_version(path) == expected


def test_read_pyproject_version_follows_a_symlinked_file(
    tmp_path: Path,
) -> None:
    """A symlinked pyproject.toml (monorepo layouts) still resolves."""
    import portalocker.__about__ as about

    real = tmp_path / 'real.toml'
    real.write_text("[project]\nname = 'portalocker'\nversion = '9.9.9'\n")
    link = tmp_path / 'pyproject.toml'
    link.symlink_to(real)

    assert about._read_pyproject_version(link) == '9.9.9'


def test_read_pyproject_version_rejects_undecodable_bytes(
    tmp_path: Path,
) -> None:
    """A file that is not UTF-8 reads as nothing, as before."""
    import portalocker.__about__ as about

    path = tmp_path / 'pyproject.toml'
    path.write_bytes(b"[project]\nname = 'portalocker'\nversion = '9.\xff9'\n")

    assert about._read_pyproject_version(path) is None


def test_read_prefix_drops_a_multibyte_character_cut_by_the_limit(
    tmp_path: Path,
) -> None:
    """A character straddling the bound is dropped, the rest is read."""
    import portalocker.__about__ as about

    path = tmp_path / 'pyproject.toml'
    body = 'x' * 15 + 'é' + 'tail'
    path.write_bytes(body.encode('utf-8'))

    assert about._read_prefix(path, 16) == 'x' * 15


def test_read_prefix_keeps_rejecting_undecodable_bytes(tmp_path: Path) -> None:
    """An invalid byte inside the bound still reads as nothing."""
    import portalocker.__about__ as about

    path = tmp_path / 'pyproject.toml'
    path.write_bytes(b'x' * 5 + b'\xff' + b'x' * 20)

    assert about._read_prefix(path, 16) is None
    truncated = tmp_path / 'short.toml'
    truncated.write_bytes(b'x' * 5 + 'é'.encode()[:1])
    assert about._read_prefix(truncated, 16) is None
