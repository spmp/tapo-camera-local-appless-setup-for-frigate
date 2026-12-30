#!/usr/bin/env bash
# The project's check: what must pass before anything merges. Run it from anywhere in the checkout.
# Needs Nix, or Python 3 with the `cryptography` package.
#   1. the tool's self-test: a fake camera that speaks the same protocol (tapo_local.py --self-test)
#   2. every example Nix file parses (nix-instantiate --parse), when Nix is present
# Exit 0 only if all pass.
set -euo pipefail
root=$(git rev-parse --show-toplevel 2>/dev/null || pwd)
cd "$root"
[[ -f tapo_local.py ]] || { echo "check: no tapo_local.py yet, nothing to test"; exit 0; }
if command -v nix >/dev/null; then
  nix shell --impure --expr \
    'with (import (builtins.getFlake "nixpkgs") {}); python3.withPackages (p: [p.cryptography])' \
    -c python3 -I tapo_local.py --self-test
  for f in $(git ls-files 'examples/*.nix'); do
    nix-instantiate --parse "$f" >/dev/null || { echo "check: $f doesn't parse" >&2; exit 1; }
  done
else
  python3 -I tapo_local.py --self-test
fi
echo "check: passed"
