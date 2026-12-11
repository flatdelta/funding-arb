# Lighter native signer

Lighter signs requests through a native shared library that is not kept in
this repository. It is needed only for authenticated calls on Lighter.

Take the library for your platform from the `lighter/signers/` directory of the
[lighter-python](https://github.com/elliottech/lighter-python) release pinned
in `pyproject.toml`, put it here (for example
`vendor/lighter/lighter-signer-linux-amd64.so`) and point
`LIGHTER_SIGNER_LIBRARY_PATH` at it. The Docker image copies this directory.
