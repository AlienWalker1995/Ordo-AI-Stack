# Contributing

This repository is a showcase of one person's work. Pull requests and issues from others are not accepted. The rules below are the ones the owner's own changes follow.

> **The stack is Ordo, defined and operated entirely from the repo root.** Config is rendered from `ordo.yaml` (tracked template: `ordo.example.yaml`).

## Building and testing the stack

- **Tests (no host Python needed)** - run in a throwaway container:
  ```bash
  docker run --rm -v "$PWD:/w" -w /w python:3.11-slim \
    sh -c "pip install -q -r requirements-dev.txt && PYTHONPATH=. python -m pytest -q tests/substrate"
  ```
  (or `pip install -r requirements-dev.txt` then `PYTHONPATH=. python -m pytest tests/substrate` from the repo root). The main suite is `pip install -r tests/requirements.txt`, then `python -m pytest tests/ -q --ignore=tests/substrate`. CI runs both, the substrate job path-gated; see `.github/workflows/ci.yml`.
- **Render + deploy:** edit the declarative source (`out/ordo.yaml`), then `python -m ordo render` and `ordo up --all` from the repo root (never a hand-assembled compose bring-up). Never hand-edit `out/*`: it's regenerated. See [`docs/operator-guide.md`](docs/operator-guide.md).
- **Service images** (`ordo/<name>`) are built by `ordo build <svc>` (or `ordo build --all`), which tags each with the commit that last changed its build context; never by hand.

## Pull request rules

Four rules apply to every change:

- **Target the default branch.** Base every pull request on `main`; a stacked pull request merges into its base branch and its content never ships.
- **No AI-assistant attribution** in a commit message or in a pull request's title and body (no `Co-Authored-By` line naming an assistant, no "Generated with" footer).
- **No em dash** in a commit message, a pull request's title and body, or a tracked Markdown file. Use a comma, a colon, parentheses or a plain hyphen.
- **A changelog entry is a fragment file, never an edit of `CHANGELOG.md`.** A change worth an entry adds one new file, `changelog.d/<category>-<slug>.md`, holding that one entry ([`changelog.d/README.md`](changelog.d/README.md) has the rule and an example). Two pull requests then never touch the same lines, so they cannot conflict over the changelog. The owner folds the fragments into `CHANGELOG.md` with `python scripts/ci/changelog_fragments.py assemble`, in a pull request that changes `CHANGELOG.md`, deletes fragments and does nothing else.

`scripts/ci/pr_rules.py` checks them in the `PR rules` workflow and in the `commit-msg` hook (enable hooks once per clone with `git config core.hooksPath .githooks`). To fix a failing commit message, amend or reword the commit (`git commit --amend`, or `git rebase -i` for an older one), then push. For a pull request's title or body, edit it on the pull request.

## Edge serving contract

Every UI serves at its origin **root** behind a plain SSO reverse_proxy (`import sso_service <upstream>`); **no** edge- or sidecar-side path rewriting (`handle_path`/`strip_prefix`, `X-Forwarded-Prefix` injection, `sub_filter`) in a UI block - enforced by `tests/test_caddyfile_invariants.py`. Exceptions: Grafana's native same-origin `/grafana/` embed, and Hermes (`:8447`, `import self_authenticating_service`), whose dashboard runs its own Google sign-in because its desktop app cannot pass oauth2-proxy, and Immich (`:8451`, the same import), which has its own accounts because its phone apps cannot pass it either.

## Security review checklist (every PR)

- [ ] No secrets introduced in code or compose (check `git diff` for tokens)
- [ ] New services: non-root user, `hardened: true` in the manifest (capabilities dropped, no-new-privileges, process and memory ceilings), log rotation
- [ ] New endpoints: auth required for mutating operations
- [ ] New MCP servers: `kind: mcp` manifest with an explicit `network:` and only the `env:` / `secrets:` the server needs; granted to the keys that should see it
- [ ] No new host port exposures without justification
- [ ] Audit events emitted for all privileged actions
- [ ] New env vars documented in [Configuration](docs/configuration.md), `ordo.example.yaml`, and `out/secrets.env.example`

## What not to commit

This repo is public. **Never commit**:

- **`out/secrets.env`**: operator secret values (materialized from the secret store by `ordo secrets materialize`). Gitignored.
- **`ordo.yaml`** - operator-real source (host paths, tailnet hostname/IP). Only `ordo.example.yaml` is tracked. Gitignored.
- **`data/`** - user-specific runtime state (Hermes session data, Discord guild/user IDs, MCP config). Gitignored.
- **`models/`** - model files. Gitignored.

Shared code should use placeholders (e.g. `YOUR_GUILD_ID`) or read from environment variables. See [SECURITY.md](SECURITY.md) for details.

### Nothing published identifies the operator

Published means more than tracked files: a commit message, a commit's author address, a PR title or body and a CI log are public the moment they are pushed or posted, and a later rewrite does not recall them from forks and caches.

| Never | Use instead |
|---|---|
| A person's name, a real email address, a chat-platform user, server or channel id | `me@example.com`, the fixture ids the tests already use |
| A commit author address that is a real mailbox | The Git host's noreply address |
| A real tailnet name, host name, LAN or tailnet address, domain | `<tailnet>.ts.net`, `tail1234`, `100.64.0.x`, `example.com` |
| A user's home path or one machine's layout | `<repo>`, `/home/me/dev`, "the checkout" |
| The name of the operator's private repo or of their other projects, sites and services | A generic name (`media-stack`, `homepage`) |
| A secret in any form, including an encrypted store (`*.sops`, `*.age`), a key or a `.env` | Nothing. The secret store lives in a private repo |
| Identifiers of external accounts: OAuth client ids, cloud project ids, tunnel ids, webhook URLs | A placeholder of the same shape |
| The state of one real deployment: what it binds, exposes, leaves unpatched, or costs to run | The product's behaviour and its options, stated generally |
| Product requirement docs, vision docs and decision records | They are the operator's and live outside this repo |

The test for a sentence: would it still be true, and still useful, on someone else's install?

`scripts/ci/public_hygiene.py` checks tracked files and their paths, commit messages, author addresses and the PR title and body, in the pre-push hook, the `Public hygiene` workflow and the Pytest job. Enable the hook once per clone: `git config core.hooksPath .githooks`. The operator's own names come from a denylist kept outside the repo (`ORDO_HYGIENE_DENYLIST`, or the file named by `git config ordo.hygieneDenylistFile`), one regular expression per line, written as plain substrings (a word boundary misses a name that follows an escape letter or an underscore; escape a regex metacharacter such as `(` with a backslash). A finding never prints the match. A file is never exempted to make a failure go away.
