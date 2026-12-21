#!/usr/bin/env nix-shell
#!nix-shell -i bash -p nixos-rebuild coreutils

set -eo pipefail
export TMPDIR=/tmp

DIR=$(git rev-parse --show-toplevel)
VERB=${1:-switch}
TARGET=${2:-staging}

# What to deploy where. The dedicated host's SSH ports are in infra/dedicated/topology.nix.
case "$TARGET" in
  staging)
    ATTR=dedicated-staging HOST=65.21.200.158 PORT=2211 ;;
  # The retired Hetzner Cloud VM, which relays to the host until DNS moves.
  hetzner-staging)
    ATTR=staging HOST=188.245.41.195 PORT=22 ;;
  production)
    ATTR=production HOST=tracker.security.nixos.org PORT=22 ;;
  host)
    ATTR=dedicated-host HOST=65.21.200.158 PORT=2200 ;;
  support)
    ATTR=dedicated-support HOST=65.21.200.158 PORT=2212 ;;
  *)
    echo "usage: deploy [switch|test|boot|dry-activate|build] [staging|production|host|support|hetzner-staging]" >&2
    exit 1 ;;
esac
export NIX_SSHOPTS="-p $PORT ${NIX_SSHOPTS:-}"
DEFAULT_ARGS=(--file "$DIR" --attr "$ATTR" --use-substitutes)

# Note: we could refactor the conditional here.
# But `nixos-rebuild build --target-host ...` requiring network operations is an unexpected bug.
# Therefore, we keep the two conditionals separated for the day when we will
# replace `nixos-rebuild` by a tool that does not have this bug but similar
# semantics.
# Example: `colmena apply dry-activate` then `colmena build` does have these
# properties and would make the second conditional disappear.

if [[ "$VERB" != "build" ]]; then
  # Perform a dry-activation first.
  echo "dry-activating the configuration first..."
  nixos-rebuild dry-activate "${DEFAULT_ARGS[@]}" --target-host root@$HOST
else
  echo "skipping the dry-activation as we are using an offline verb."
fi


if [[ "$VERB" != "build" ]]; then
  echo "$VERB-ing the configuration now."
  nixos-rebuild $VERB "${DEFAULT_ARGS[@]}" --target-host root@$HOST
else
  echo "building the configuration now."
  nixos-rebuild build "${DEFAULT_ARGS[@]}"
fi
