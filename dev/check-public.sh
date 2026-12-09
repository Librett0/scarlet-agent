#!/bin/sh
# Fails if a forbidden string appears in a tracked file (or in the file name).
#   dev/check-public.sh [repo-dir]          repo-dir defaults to the current git repository
# The forbidden strings (names, accounts, host names, paths of one machine) are listed one per line, case-insensitively,
# in an untracked local file: ~/.config/scarlet/private-words.txt, or the file named by SCARLET_PRIVATE_WORDS.
# Blank lines and lines starting with # are ignored. The file itself is never part of the repository.
# Also fails on things that look like secrets: private keys, GitHub/API tokens, e-mail addresses outside an allow-list.
set -u
repo="${1:-.}"
words="${SCARLET_PRIVATE_WORDS:-$HOME/.config/scarlet/private-words.txt}"
cd "$repo" || exit 2
git rev-parse --git-dir >/dev/null 2>&1 || { echo "check-public: $repo is not a git repository" >&2; exit 2; }
[ -f "$words" ] || { echo "check-public: no word list at $words (one forbidden string per line)" >&2; exit 2; }
fail=0
list=$(mktemp); trap 'rm -f "$list"' EXIT
git ls-files -z | tr '\0' '\n' > "$list"

pat=$(mktemp); trap 'rm -f "$list" "$pat"' EXIT
grep -v '^[[:space:]]*\(#\|$\)' "$words" > "$pat"
[ -s "$pat" ] || { echo "check-public: the word list is empty" >&2; exit 2; }

# 1. forbidden words in file names and contents (binary files are searched as text too)
if grep -iFf "$pat" "$list" | sed 's/^/name: /' | grep .; then fail=1; fi
while IFS= read -r f; do
  [ -f "$f" ] || continue
  if grep -aniFf "$pat" -- "$f" | cut -c1-160 | sed "s|^|$f:|" | grep .; then fail=1; fi
done < "$list"

# 2. things that look like secrets, whoever they belong to
while IFS= read -r f; do
  [ -f "$f" ] || continue
  case "$f" in web/vendor/*) continue ;; esac
  if grep -anE -- '-----BEGIN [A-Z ]*PRIVATE KEY-----|gh[pousr]_[A-Za-z0-9]{30,}|sk-[A-Za-z0-9]{30,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,}' "$f" | cut -c1-120 | sed "s|^|$f: secret-like: |" | grep .; then fail=1; fi
  if grep -anE -- '/home/[a-z][a-z0-9_-]*/' "$f" | grep -vE '/home/(you|user|name)/' | cut -c1-120 | sed "s|^|$f: absolute home path: |" | grep .; then fail=1; fi
  if grep -anoE -- '[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[a-z]{2,}' "$f" | grep -viE '@(example\.(com|org)|users\.noreply\.github\.com)' | sed "s|^|$f: e-mail: |" | grep .; then fail=1; fi
done < "$list"

if [ "$fail" = 0 ]; then echo "check-public: clean ($(wc -l < "$list") files)"; else echo "check-public: FAILED" >&2; fi
exit $fail
