"""Version and package metadata helpers for portalocker.

This module resolves the runtime version by preferring installed package
metadata and falling back to parsing the local ``pyproject.toml`` when
needed.
"""

import os
import re
import stat
from importlib import metadata as importlib_metadata
from pathlib import Path

__package_name__ = 'portalocker'
__author__ = 'Rick van Hattem'
__email__ = 'wolph@wol.ph'
__description__ = 'Wraps the portalocker recipe for easy usage'
__url__ = 'https://github.com/WoLpH/portalocker'

#: Bytes of ``pyproject.toml`` the fallback is prepared to read. The
#: ``[project]`` table of this package sits in the first few kilobytes
#: of its own file; anything larger than this is not that file.
_PYPROJECT_READ_LIMIT: int = 64 * 1024


def _read_prefix(path: Path, limit: int) -> str | None:
    """Read at most ``limit`` bytes from the regular file at ``path``.

    The probe runs at import time against a directory the package does
    not own (the one above it), so it never reads anything but a regular
    file, never blocks on a FIFO, and never reads more than ``limit``
    bytes. A symlinked file is followed, as it was before the bound
    existed, since some checkout layouts link their ``pyproject.toml``.
    A file that is not UTF-8 reads as nothing, as before. A multibyte
    character that the bound cuts in half is dropped and the prefix
    before it is returned.

    Args:
        path: The file to read.
        limit: The number of bytes to read at most.

    Returns:
        The decoded prefix, or ``None`` when the file could not be read
        or is not a regular file.
    """
    flags: int = (
        os.O_RDONLY
        | getattr(os, 'O_NONBLOCK', 0)
        | getattr(os, 'O_CLOEXEC', 0)
        | getattr(os, 'O_BINARY', 0)
    )
    try:
        fd: int = os.open(path, flags)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        raw: bytes = os.read(fd, limit)
    except OSError:
        return None
    finally:
        os.close(fd)
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError as error:
        cut_by_bound: bool = (
            len(raw) == limit
            and error.end == len(raw)
            and error.reason == 'unexpected end of data'
        )
        if not cut_by_bound:
            return None
        return raw[: error.start].decode('utf-8')


def _unquote(value: str) -> str | None:
    """Return the content of a basic or literal single-line TOML string.

    A trailing comment after the closing quote is allowed, a
    triple-quoted string, an unterminated one or anything but a
    comment after the closing quote is not a version.
    """
    value = value.strip()
    if len(value) < 2 or value[0] not in '\'"':
        return None
    quote: str = value[0]
    if value.startswith(quote * 3):
        return None
    closing: int = value.find(quote, 1)
    if closing == -1:
        return None
    rest: str = value[closing + 1 :].strip()
    if rest and not rest.startswith('#'):
        return None
    inner: str = value[1:closing]
    return inner or None


def _normalise_name(name: str | None) -> str | None:
    """Normalise a project name the way PEP 503 compares them."""
    if name is None:
        return None
    return re.sub(r'[-_.]+', '-', name).lower()


def _end_of_string(line: str, index: int, closing: str) -> int:
    """Return the index behind the string that is open at ``index``.

    Args:
        line: The line being scanned.
        index: A position inside the string.
        closing: The delimiter that ends the string: one quote, or three
            for a multi-line string.

    Returns:
        The index of the first character after the closing delimiter,
        or ``-1`` when the string does not end on this line.
    """
    while index < len(line):
        if line[index] == '\\' and closing[0] == '"':
            # Only basic strings escape, literal ones take a backslash
            # as it is.
            index += 2
        elif line.startswith(closing, index):
            index += len(closing)
            # A multi-line string may end in up to two quotes of its
            # own, right in front of the delimiter.
            while len(closing) == 3 and line.startswith(closing[0], index):
                index += 1
            return index
        else:
            index += 1
    return -1


def _follow_value(line: str, depth: int, closing: str) -> tuple[int, str]:
    """Follow a TOML value across one line.

    A value continues on the next line while an array or inline table
    is open, or inside a multi-line string. Brackets inside a string or
    behind a ``#`` do not count.

    Args:
        line: The line to scan.
        depth: The number of arrays and inline tables open before it.
        closing: The delimiter of the multi-line string open before it,
            or an empty string.

    Returns:
        The depth and the open multi-line delimiter after the line.
    """
    index: int = 0
    while index < len(line):
        if closing:
            index = _end_of_string(line, index, closing)
            if index == -1:
                break
            closing = ''
            continue
        char: str = line[index]
        index += 1
        if char == '#':
            break
        index, depth, closing = _scan_char(line, index, char, depth)
    # A single-line string ends with its line, closed or not.
    return depth, closing if len(closing) == 3 else ''


def _scan_char(
    line: str,
    index: int,
    char: str,
    depth: int,
) -> tuple[int, int, str]:
    """Account for one character of a TOML value outside a string.

    Args:
        line: The line being scanned.
        index: The position right after `char`.
        char: The character to account for.
        depth: The number of arrays and inline tables open before it.

    Returns:
        The position to scan on from, the depth after `char`, and the
        delimiter of the string `char` opens, or an empty string.
    """
    if char in '\'"':
        closing: str = char * 3 if line.startswith(char * 2, index) else char
        return index + len(closing) - 1, depth, closing
    if char in '[{':
        return index, depth + 1, ''
    if char in ']}' and depth:
        return index, depth - 1, ''
    return index, depth, ''


def _read_pyproject_version(path: Path) -> str | None:
    """Read the version from a ``pyproject.toml`` file if available.

    A single linear pass over a bounded prefix of the file: only a
    ``version`` key inside the ``[project]`` table counts, and only
    when that table's ``name`` is this package. A ``pyproject.toml`` of
    some other project above a vendored copy therefore never supplies
    the version, and a huge planted file cannot stall the import. A
    line that starts with ``[`` is a table header only outside every
    array, inline table and multi-line string, so a nested array
    written one row per line does not end the table. It is
    intentionally minimal to avoid runtime dependencies while keeping
    types precise.

    Args:
        path: Path to the ``pyproject.toml`` file.

    Returns:
        The version string if it could be determined, otherwise ``None``.
    """
    content: str | None = _read_prefix(path, _PYPROJECT_READ_LIMIT)
    if content is None:
        return None
    values: dict[str, str | None] = _project_name_and_version(content)
    if _normalise_name(values.get('name')) != _normalise_name(
        __package_name__
    ):
        return None
    return values.get('version')


def _project_name_and_version(content: str) -> dict[str, str | None]:
    """Collect ``name`` and ``version`` of the ``[project]`` table.

    Args:
        content: The text of a ``pyproject.toml`` file.

    Returns:
        The unquoted value of ``name`` and of ``version`` that the
        ``[project]`` table sets, the last one where a key repeats.
    """
    values: dict[str, str | None] = {}
    in_project: bool = False
    depth: int = 0
    closing: str = ''
    for raw_line in content.splitlines():
        line: str = raw_line.strip()
        if depth or closing:
            depth, closing = _follow_value(line, depth, closing)
            continue
        if line.startswith('['):
            if in_project:
                break
            # A comment may follow the header, as in `[project] # main`.
            in_project = line.partition('#')[0].rstrip() == '[project]'
            continue
        depth, closing = _follow_value(line, depth, closing)
        if not in_project or '=' not in line:
            continue
        key, _, value = line.partition('=')
        key = key.strip()
        if key in ('name', 'version'):
            values[key] = _unquote(value)
    return values


def get_version() -> str:
    """Return the package version at runtime.

    Prefers installed package metadata. When running from a source tree it
    falls back to parsing the ``pyproject.toml`` ``[project].version``
    field.

    Returns:
        The resolved version string. Returns ``'0.0.0'`` as a last resort.
    """
    try:
        return importlib_metadata.version(__package_name__)
    except Exception:
        pass

    root = Path(__file__).resolve().parent.parent
    version = _read_pyproject_version(root / 'pyproject.toml')
    return version or '0.0.0'


__version__ = get_version()
