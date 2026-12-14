#!/usr/bin/env bash
# Quick checks for the current working tree, without the VM:
# lint Python files changed since HEAD~1, migrations, API client types, frontend lint,
# and the `shared`, `api` and `feeds` tests. Pass `web` to also run the `webview` tests.
#
#   contrib/quick-check.sh [web]
#   git rebase -x "contrib/quick-check.sh web" <base>   # every commit, one at a time
#
# For the full CI on every commit at once, use `contrib/check-commits.sh`.
set -euo pipefail

root=$(git rev-parse --show-toplevel)
if ! command -v pg-up >/dev/null; then
  exec nix-shell "$root/default.nix" -A dev --run "$(printf '%q ' "$0" "$@")" \
    2> >(grep -v -e '^fetching ' -e "^warning: Git tree '.*' is dirty" >&2)
fi

status=0
check() {
  local name=$1 out
  shift
  if out=$("$@" 2>&1); then
    echo "ok   $name: $(tail -1 <<<"$out")"
  else
    echo "FAIL $name"
    tail -20 <<<"$out" | sed 's/^/     /'
    status=1
  fi
}

echo "== $(git log --oneline -1)"
cd "$root"
mapfile -t changed < <(git diff --name-only --diff-filter=d HEAD~1 -- '*.py' 2>/dev/null)
if [ ${#changed[@]} -gt 0 ]; then
  check "ruff format" ruff format --check "${changed[@]}"
  check "ruff" ruff check "${changed[@]}"
  check "pyright" pyright "${changed[@]}"
fi

cd "$root/src"
check "migrations" manage makemigrations --check --dry-run
check "schema" manage spectacular --file ../frontend/schema.yaml

cd "$root/frontend"
check "api client" npm run generate-api:local
check "tsc" npx tsc --noEmit
check "biome" biome check src

cd "$root/src"
# Separate invocations: the suites register the same pytest plugins.
suites=(shared api feeds)
if [ "${1:-}" = web ]; then
  check "vite build" bash -c "cd ../frontend && npx vite build --configLoader runner"
  suites+=(webview)
fi
for m in "${suites[@]}"; do
  check "$m" pytest -p no:cacheprovider -q -p no:warnings --pyargs "$m"
done

exit $status
