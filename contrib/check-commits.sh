#!/usr/bin/env bash
# Build CI targets for every commit in <base>..HEAD, all commits in parallel.
#
#   contrib/check-commits.sh <base> [attr...]
#
# Attributes default to `git-hooks tests`. Each commit is built from a clean
# `fetchGit` copy, so uncommitted changes are ignored and the checkout stays free.
set -u

base=${1:?usage: $0 <base> [attr...]}
shift
[ $# -gt 0 ] || set -- git-hooks tests

repo=$(git rev-parse --show-toplevel)
logs=$(mktemp -d -t check-commits.XXXXXX)
commits=$(git rev-list --reverse "$base"..HEAD) || exit 1
[ -n "$commits" ] || { echo "no commits in $base..HEAD"; exit 0; }

attrs=()
for a in "$@"; do attrs+=(-A "$a"); done

for c in $commits; do
  (
    nix-build --no-out-link --keep-going "${attrs[@]}" \
      --argstr repo "$repo" --argstr rev "$c" \
      -E '{ repo, rev }: import (builtins.fetchGit { url = repo; inherit rev; allRefs = true; }) { }' \
      >"$logs/$c.log" 2>&1
    echo $? >"$logs/$c.status"
  ) &
done
wait

failed=0
for c in $commits; do
  st=$(cat "$logs/$c.status")
  if [ "$st" = 0 ]; then
    echo "PASS $(git log --format='%h %s' -1 "$c")"
  else
    failed=1
    echo "FAIL $(git log --format='%h %s' -1 "$c")"
    grep -E "FAILED|error:" "$logs/$c.log" | tail -8 | sed 's/^/    /'
  fi
done
echo "logs: $logs"
exit $failed
