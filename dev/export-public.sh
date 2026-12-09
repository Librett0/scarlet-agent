#!/bin/sh
# Exports a ref of this repository as a brand-new repository with ONE commit, so the public project carries none of the
# private history (author names and e-mails, old paths and notes).
#   dev/export-public.sh <ref> <target-dir> "<author name>" <author-email> [commit message]
# The target must not exist or must be empty. It gets a fresh `git init`, the tree of <ref> (git archive, so ignored and
# untracked files stay behind) and one commit by the given author, then dev/check-public.sh runs on it. Nothing is
# pushed and no remote is added: you do that yourself.
set -eu
[ $# -ge 4 ] || { sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//' >&2; exit 2; }
ref="$1"; target="$2"; name="$3"; email="$4"; msg="${5:-Scarlet Agent}"
here="$(cd "$(dirname "$0")/.." && pwd)"
git -C "$here" rev-parse --verify --quiet "$ref^{commit}" >/dev/null || { echo "export-public: unknown ref $ref" >&2; exit 2; }
if [ -e "$target" ] && [ -n "$(ls -A "$target" 2>/dev/null)" ]; then echo "export-public: $target is not empty" >&2; exit 2; fi
mkdir -p "$target"
git -C "$here" archive --format=tar "$ref" | tar -x -C "$target"
cd "$target"
git init -q -b main
git -c user.name="$name" -c user.email="$email" add -A
GIT_AUTHOR_NAME="$name" GIT_AUTHOR_EMAIL="$email" GIT_COMMITTER_NAME="$name" GIT_COMMITTER_EMAIL="$email" \
  git -c user.name="$name" -c user.email="$email" -c commit.gpgsign=false commit -q -m "$msg"
echo "export-public: committed $(git rev-parse --short HEAD) in $target"
"$here/dev/check-public.sh" "$target"
