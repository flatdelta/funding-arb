# Security

## Reporting a vulnerability

Please do not open a public issue for a security problem. Use GitHub's private
reporting instead: the **Security** tab of this repository, then
**Report a vulnerability**.

Include what you found, how to reproduce it and what an attacker could do with
it. You will get an acknowledgement, and a fix or a decision as soon as the
report has been assessed.

## Scope

Anything that could move funds, leak credentials or make the engine hold an
unhedged position is in scope: signers, order and withdrawal paths, the halt
switch, the exposure guardian, config loading.

## Handling secrets

- API keys, private keys and passphrases belong in untracked `.env.*` files.
  Never commit a populated env file.
- Give trading keys no withdrawal permission. Keep keys that can withdraw in a
  separate process with its own env file.
- Restrict keys by IP where the venue allows it.
- Every key literal in the test suite is a public development key or a
  deterministic dummy. Do not replace one with a key you use anywhere.
