#!/usr/bin/env bash
# Publish the Claude Code plugin (integrations/claude-code) to its public repo.
#
# The public repo gets only the plugin folder, with only the commits that touched it, so nothing else
# from this private repo is published. Run from a clean working tree on the branch you want to release.
#
#   scripts/release-plugin.sh            # validate, then push to main
#   scripts/release-plugin.sh --dry-run  # validate and show what would be pushed
set -euo pipefail

PREFIX="integrations/claude-code"
REMOTE="https://github.com/sniffdog-dev/sniffdog_plugin.git"
BRANCH="plugin-release"

cd "$(git rev-parse --show-toplevel)"

if [ -n "$(git status --porcelain -- "$PREFIX")" ]; then
  echo "Uncommitted changes in $PREFIX. Commit them first." >&2
  exit 1
fi

claude plugin validate "$PREFIX" --strict

git subtree split --prefix="$PREFIX" -b "$BRANCH" >/dev/null
git branch -f "$BRANCH" "$(git subtree split --prefix="$PREFIX")" >/dev/null

echo "Files to publish:"
git ls-tree -r --name-only "$BRANCH" | sed 's/^/  /'

if [ "${1:-}" = "--dry-run" ]; then
  echo "Dry run: nothing pushed."
  exit 0
fi

git push "$REMOTE" "$BRANCH:main"
echo "Published $(git rev-parse --short "$BRANCH") to $REMOTE"
