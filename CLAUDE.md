# Local conventions

- When committing, instead of the co-authored-by tag, use "Assisted-by: Claude <insert model name> (Claude Code)"
- Commit messages are conventional commits (`fix(nix): ...`, `feat: ...`); a commitizen hook enforces this.
- Don't generate long commit message bodies, they're not usually helpful.
- Target python 3.14
- Be sparing with comments.
- When reviewing a PR, don't stop at `gh pr view` and the diff. Unless it's already checked out locally, check it
  out in a worktree (`gh pr checkout <n>`) and try it out: run the tests, poke at it in the `dev` shell, or write
  a quick test when something looks off.
- Directory layout and patterns (e.g. registering `pgpubsub` listeners, which fail silently otherwise) are in
  `CONTRIBUTING.md`; workflows are in `docs/hacking.md`.

# Development

See "Working without the VM" in `docs/hacking.md`.

```
nix-shell -A dev  # test settings, dummy credentials, Playwright browsers
# inside the shell
pg-up             # start the dev database (`pg-down` stops it)
manage            # Django's manage.py
```

- Don't `npm ci`; the shell symlinks `frontend/node_modules`.
- State lives in `.dev/` in the checkout and survives restarts, but the Postgres process doesn't: run `pg-up` again.
- pytest starts its own Postgres, so it only needs the shell, not `pg-up`.
- Build the frontend with `npx vite build --configLoader runner` in `frontend/` (plain `vite build` fails on the
  read-only `node_modules`).

## Checks

- `contrib/quick-check.sh [web]`: runs all pre-commit hooks, checks migrations, the API client and frontend
  types, and runs the `shared`, `api` and `feeds` tests (`web` adds `webview`). It runs in the working tree, so
  don't switch branches while it runs. Use `git rebase -x "contrib/quick-check.sh web" <base>` for each commit.
- `contrib/check-commits.sh <base> [attr...]` (preferred for whole branches): builds CI's targets
  (default `git-hooks tests`) for every commit in `<base>..HEAD` at once, from `fetchGit` copies, so the checkout
  stays usable. `tests` includes the NixOS VM test, which needs KVM. Legacy `nix-build` has no `-L`; it prints a
  log directory, and `grep -oE '[0-9]+ passed[^=]*in [0-9.]+s' <logs>/*.log` shows the suites really ran.
- `nix-build -A git-hooks` runs every pre-commit lint (ruff, pyright, biome, prettier, vale, ...) on the working tree.
- Nix builds (`git-hooks`, the frontend, the NixOS systems) only see files Git tracks: `git add -N` new files
  first, or they're silently left out.

## Nix

- This isn't a flake: use `nix-build -A` / `nix-instantiate -A` with `default.nix` (`staging`, `production`,
  `tests.vm`, ...).
- To show an infra refactor changes nothing, compare
  `nix-instantiate -A production.config.system.build.toplevel` (and `staging`) before and after.
- Production runs PostgreSQL 15; the tests and the `dev` shell use the same version. Measure performance on it.

## Performance testing

- Size test data from the `count` fields of the public API, e.g. `https://tracker.security.nixos.org/api/v1/...`.
- Bulk-load with triggers off (`SET session_replication_role = replica`, or `pgtrigger.ignore()`), or the
  pghistory and pgpubsub triggers make it take hours.

## Dev server for manual testing

In the `dev` shell: build the frontend, `pg-up`, `manage migrate`, seed with a script piped into
`manage shell`, then `manage runserver`. GitHub login doesn't work with the dummy credentials;
`manage dev_login <user> [--security-team] [--committer] [--superuser]` prints a single-use login link
(`/dev/login/...`, only routed when `PRODUCTION` is off). API calls can use a knox token instead.

## Gotchas

- Run the `shared` and `api` suites in separate pytest invocations ("Plugin already registered" otherwise).
- After rebuilding the frontend, restart the dev server: django-vite caches the manifest, so it keeps serving the
  old bundle names.
