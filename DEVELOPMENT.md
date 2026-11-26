# Python development and release tests

The plugin is loaded directly from its directory by Hermes. The uv project and
lock live under `dev/`, not at the plugin root: Hermes's installer reads a root
`pyproject.toml` as a plugin package declaration. The development project does
not install the plugin or add PyPI runtime dependencies. Hermes supplies its
own interpreter, FastAPI, and safety integration at runtime. Do not point uv at
the live Hermes environment.

## Supported interpreter

The supported and tested host range is CPython **>=3.14,<3.15**. The current
Hermes source declares >=3.11,<3.15 for its updater but explicitly supports 3.14
for normal operation. Older versions are not claimed supported here; expand the
range only after testing against an appropriate Hermes host. The commands below
require a uv-managed interpreter and never select a system, Homebrew, or pyenv
Python. uv may download its own Python if necessary.

## Fresh setup

Install uv separately according to its official instructions. From the plugin
repository root, using a writable development-only directory outside the plugin
and outside Hermes's environment:

```sh
export UV_PROJECT_ENVIRONMENT="$HOME/.cache/hermes-imark/test-venv"
uv sync --project dev --locked --managed-python --python 3.14 --group test
uv python find --managed-python 3.14
"$UV_PROJECT_ENVIRONMENT/bin/python" --version
"$UV_PROJECT_ENVIRONMENT/bin/python" -m playwright install chromium
```

The environment must remain outside the plugin tree: Hermes packages prohibit
internal symlinks, and virtual environments contain them. `dev/uv.lock` pins test
and transitive packages; changing dependencies requires `uv lock --project dev` and review.
Playwright downloads its own browser to its cache. Node and npm are also needed:
the release suite runs `npm ci --ignore-scripts` and rebuilds the renderer in a
temporary copy, comparing it byte-for-byte to the committed distribution.

## Release test

Use a real, compatible Hermes source checkout (not mock safety modules):

```sh
export HERMES_AGENT_SOURCE="$HOME/.hermes/hermes-agent"
"$UV_PROJECT_ENVIRONMENT/bin/python" release_tests.py
```

The runner creates temporary `HERMES_HOME` and `IMARK_PENDING_DIR` values
before discovery and for all child processes; it does not use the live profile
or pending directory. FastAPI/TestClient and the real
`agent.file_safety` integration test and the real Hermes plugin-declaration
check are mandatory: unavailable, skipped, or failing integration makes the
release command exit nonzero. The declaration check verifies that Hermes sees
no package installation or Python-version gate at the plugin root. Renderer build and
browser tests are part of the suite. Platform-specific filesystem tests and
optional upstream-Imark parity tests may skip when prerequisites are absent;
inspect and report all skip reasons. To run the parity tests on machines without
Imark.app, set `IMARK_UPSTREAM_MJS` to the pinned upstream `imark.mjs` matching
the SHA-256 in `tests/test_comments.py`.

For an individual unit test, isolate state yourself as well, for example:

```sh
HERMES_HOME="$HOME/.cache/hermes-imark/unit-hermes" \
IMARK_PENDING_DIR="$HOME/.cache/hermes-imark/unit-pending" \
"$UV_PROJECT_ENVIRONMENT/bin/python" -m unittest discover -s tests -p 'test_comments.py' -v
```

Never use a real Hermes home or real Imark pending directory for test state.
