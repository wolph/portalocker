# Contributing to Portalocker

<!-- ppt-begin: reporting -->
## Reporting bugs

Search the [existing issues](https://github.com/wolph/portalocker/issues) first, then open
a [new issue](https://github.com/wolph/portalocker/issues/new/choose) with the bug report
form. It asks for a reproduction, the real output and your versions, because
those are needed to find the cause.

Report a vulnerability privately instead, as described in
[SECURITY.md](https://github.com/wolph/portalocker/blob/develop/SECURITY.md).
<!-- ppt-end: reporting -->

## Setting up

Install the development tools from a checkout:

```console
uv sync --group dev --python 3.13
```

Installing the git hooks runs the Ruff fixes on every commit, along with the
pyproject and notebook checks:

```console
uvx lefthook install
```

## Running the tests

Run the checks:

```console
uv run pytest
uv run tox -m check
uv run tox -e docs,distribution
```

The test suite runs file locks against the local platform and Redis locks
against fakeredis. It also tests a live Redis server when one is available.
Tests require 100% branch coverage for code reachable on the current platform.
Ruff checks formatting and lint rules. Mypy, basedpyright, pyrefly and ty check
the package and tests. Tool versions remain unpinned so new releases are tested.

To require live Redis coverage, start a disposable Redis server and run:

```console
REDIS_HOST=localhost REDIS_PORT=6379 uv run tox -e redis-live
```

Use a dedicated test server. The tests simulate connection loss and kill lock
subscriptions. The command fails if that server is unavailable.

Run `uv run tox` for the available Python and PyPy environments. Missing local
interpreters are skipped. CI checks Python 3.10 through 3.14 on Linux, macOS and
Windows, including Windows with and without the optional `pywin32` dependency.

## Documentation

The README is Markdown. The guides and API reference use Sphinx with RST and
the Furo theme. Run the documentation build after editing them:

```console
uv run tox -e docs
uv run python -m http.server --directory docs/_build/html 8000
```

Open `http://localhost:8000`. Check changed pages in light and dark themes at
desktop, tablet and mobile widths. Check full pages, component details,
keyboard focus, links and the browser console.

Python fences in the README are executed directly by the test suite in
temporary directories. RST doctests run alongside the package tests. Keep
examples runnable, use British spelling and ASCII punctuation, and use absolute
image URLs in the README so images also work on PyPI.

## Preparing a release

Update the version and changelog together. `uv run tox -e distribution` builds
the wheel and sdist, checks the PyPI description and installs both archives
in isolated environments. The publish workflow repeats distribution validation
before uploading anything to PyPI.

A complete release includes the version and changelog, a pushed tag, the PyPI
publication, a GitHub release and `master` fast-forwarded to that tag. Verify
all five. A green build alone is not a published release.

<!-- ppt-begin: formatting -->
## Automatic formatting

You don't have to spend time on formatting. On a pull request the autofix.ci
app applies the fixes Ruff can make and commits them to your branch, also when
you work from a fork. What Ruff can't fix still fails the lint check and needs
your attention.

Apply the same fixes locally with:

```console
uvx --with tox-uv tox -e ruff-fix
```
<!-- ppt-end: formatting -->

Do not spend time on quote styles and docstring capitalisation. Ruff fixes
those itself, and the autofix.ci app commits the result to your pull request
branch, so a lint failure on a fixable rule is nobody's homework. Apply the
same fixes locally with:

```console
uv run tox -e ruff-fix
```

What is left after the fixes is a real question, such as whether a
`pytest.raises(match=...)` pattern was meant as a regular expression. Those
still fail the build and want an answer rather than a rerun.

<!-- ppt-begin: ai-use -->
## AI use

You can use AI tools, as long as you have read and understood every change you
submit and answer review questions yourself. Say in one sentence which tool you
used, what it did and what you checked. Pull requests and issues that an agent
submits on its own aren't accepted.

The full text is in
[AI_POLICY.md](https://github.com/wolph/portalocker/blob/develop/AI_POLICY.md).
<!-- ppt-end: ai-use -->

<!-- ppt-begin: pull-requests -->
## Pull requests

1. Create your branch from `develop` and open the pull request against
   `develop`.
2. Keep it to one change. For a new feature or a change in behaviour, open an
   issue first so the design can be discussed before you write the code.
3. Add tests, and update the documentation if the behaviour changes. A bug fix
   comes with a test that fails without the fix.
4. Run the tests locally and list the commands in the pull request.

If a question about your pull request stays open for 14 days, it closes
automatically. Leave a comment when you have time to continue, and it can be
reopened.
<!-- ppt-end: pull-requests -->
