# Contributing

## Setup

```bash
uv sync
uv run pre-commit install
```

Python 3.14 and [uv](https://docs.astral.sh/uv/) are required. `hadolint` must
be on `PATH` for the Dockerfile hook.

## The gate

```bash
uv run pre-commit run -a
```

This is what CI runs and what a pull request must pass: ruff (format and
lint), mypy in strict mode, codespell, detect-secrets, compose linting and
pytest with the coverage gate.

## Changes

- Branch from `main`: `feature/*`, `fix/*`, `chore/*`. Open a pull request;
  nothing is committed to `main` directly.
- Commit messages follow [Conventional Commits](https://www.conventionalcommits.org/).
- Code, comments, commit messages and issues are written in English.
- A bug fix comes with a test that fails without it.
- Money is never compared on an exact boundary: venues report 4 to 8 decimals,
  the ledger keeps 18. Use a tolerance or `min()`.
- Anything on the order or money path needs a note in the pull request on how
  it was checked against a real venue or a testnet. Unit tests alone are not
  enough there.

## Licensing of contributions

The project is licensed under AGPL-3.0-or-later and is also offered under a
commercial license. By opening a pull request you agree that your contribution
is licensed under AGPL-3.0-or-later and that the maintainers may distribute it
under other license terms as well.

## Adding a venue

A venue touches the profile in `bot/infrastructure/exchanges/profiles/`, the
data daemon's collectors, the venue descriptors in `shared/` and the lanes
table. Look at how an existing venue of the same kind is wired before starting.
