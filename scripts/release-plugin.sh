#!/usr/bin/env bash
# Publish the Claude Code plugin (integrations/claude-code) to its public repo, sniffdog-dev/sniffdog_plugin.
#
# The plugin repo has its own history. This clones it, replaces its files with the plugin folder as committed here
# (files removed here are removed there), and adds one ordinary commit on top of its main: no history is rewritten
# and nothing outside the plugin folder is published. The commit is authored by your own git identity.
#
#   scripts/release-plugin.sh            # validate, then commit and push to main
#   scripts/release-plugin.sh --dry-run  # validate and show what would change
set -euo pipefail

PREFIX="integrations/claude-code"
REMOTE="https://github.com/sniffdog-dev/sniffdog_plugin.git"

cd "$(git rev-parse --show-toplevel)"
ROOT="$(pwd)"

if [ -n "$(git status --porcelain -- "$PREFIX")" ]; then
  echo "Uncommitted changes in $PREFIX. Commit them first." >&2
  exit 1
fi

claude plugin validate "$PREFIX" --strict

VERSION="$(python -c "import json;print(json.load(open('$PREFIX/.claude-plugin/plugin.json'))['version'])")"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

git clone --quiet "$REMOTE" "$WORK/plugin"
# the plugin folder exactly as committed here (not the working tree), so only reviewed content is published
git archive HEAD "$PREFIX" | tar -x -C "$WORK"
(
  cd "$WORK/plugin"
  git ls-files -z | xargs -0 -r git rm --quiet --cached
  find . -mindepth 1 -maxdepth 1 ! -name .git -exec rm -rf {} +
  cp -a "$WORK/$PREFIX/." .
  git add -A
  echo "Changes to publish (plugin $VERSION):"
  git status --short | sed 's/^/  /'
  if git diff --cached --quiet; then
    echo "Nothing changed: the plugin repo already matches."
    exit 0
  fi
  if [ "${1:-}" = "--dry-run" ]; then
    echo "Dry run: nothing pushed."
    exit 0
  fi
  git commit --quiet -m "Sniffdog plugin $VERSION"
  git push --quiet origin HEAD:main
  echo "Published $(git rev-parse --short HEAD) to $REMOTE"
)
