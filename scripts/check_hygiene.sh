#!/usr/bin/env bash
# Repo hygiene guard: exits non-zero if any guarded path is tracked by git.
#
# The list of guarded paths arrives via the GUARD_NAMES environment variable
# (newline-separated; on CI it is set from the GUARDED_PATHS repo secret, so
# this script reveals nothing about what is guarded). Local developers keep
# the same list in .git/info/exclude.
#
# Entries may be:
#   - an exact file path        docs/build-plan-fa.md
#   - a directory (trailing /)  docs/notes/
#   - a glob-ish prefix         eval/data*   (matches any continuation)
# Matching is case-insensitive (git paths are case-sensitive, filesystems
# often are not, so README.md must not slip past a readme.md entry).
# Candidates are the currently tracked files PLUS every path that ever
# appears in history, so a guarded file that was committed and later
# deleted — or deleted and re-added as a rename — is still caught.
#
# Fork pull requests receive no secrets, so GUARD_NAMES is empty there by
# construction. When CI reports a head repository different from the base
# repository (PR_HEAD_REPO != BASE_REPO), an empty list is a warning and
# a pass; on this repository itself a missing secret stays a hard error.
set -u

if [ -z "${GUARD_NAMES:-}" ]; then
  if [ -n "${PR_HEAD_REPO:-}" ] && [ -n "${BASE_REPO:-}" ] \
      && [ "$PR_HEAD_REPO" != "$BASE_REPO" ]; then
    echo "::warning::hygiene: GUARDED_PATHS secret is unavailable on fork pull requests — skipping the guarded-path check for this pull request."
    exit 0
  fi
  echo "::error::GUARD_NAMES is empty. Set the GUARDED_PATHS secret (repo"
  echo "  Settings → Secrets and variables → Actions) to a newline-separated"
  echo "  list of paths that must never be committed."
  exit 1
fi

tracked="$(git ls-files)"
history="$(git log --all --pretty=format: --name-only 2>/dev/null | sed '/^$/d' | sort -u || true)"
candidates="$(printf '%s\n%s\n' "$tracked" "$history" | sort -u)"
violations=0

while IFS= read -r name; do
  name="${name%$'\r'}"          # tolerate CRLF in the secret
  [ -z "$name" ] && continue
  glob=0
  case "$name" in
    *\**) glob=1 ;;
  esac
  prefix="${name%/}"            # docs/notes/ -> docs/notes
  prefix="${prefix%\*}"         # eval/data*  -> eval/data
  prefix="${prefix%/}"          # docs/notes/* -> docs/notes
  prefix_lc="$(printf '%s' "$prefix" | tr '[:upper:]' '[:lower:]')"
  hits="$(printf '%s\n' "$candidates" | awk -v p="$prefix_lc" -v g="$glob" '
      { l = tolower($0) }
      index(l, p) == 1 &&
      (g == 1 || length(l) == length(p) || substr(l, length(p) + 1, 1) == "/") { print }')"
  if [ -n "$hits" ]; then
    echo "::error::A file that must never be committed is tracked by git. Offending path(s):"
    printf '%s\n' "$hits"
    violations=1
  fi
done <<EOF
$GUARD_NAMES
EOF

if [ "$violations" -ne 0 ]; then
  echo "Fix: git rm --cached <path> (keep the working-tree file); never rewrite history."
  exit 1
fi
echo "hygiene: clean — no guarded path is tracked ($(printf '%s\n' "$tracked" | wc -l) tracked files checked)"
