#!/usr/bin/env bash
# Repo hygiene guard: exits non-zero if any guarded path is tracked by git,
# or if a tracked text file contains an obvious secret shape.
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
# `core.quotepath=false` keeps non-ASCII paths readable in both lists.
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

# -c core.quotepath=false: non-ASCII paths are printed as-is instead of
# octal escapes, so guard matching sees the real names.
tracked="$(git -c core.quotepath=false ls-files)"
history="$(git -c core.quotepath=false log --all --pretty=format: --name-only 2>/dev/null | sed '/^$/d' | sort -u || true)"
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

# Light content scan for obvious secret shapes in tracked text files:
# private-key headers, well-known token prefixes, and password
# assignments with a non-empty literal value. This is a backstop, not
# a credential scanner — it only looks for shapes that never belong
# in a repository. Binary files are skipped; lines with obviously
# placeholder values (empty, or made of x/*/example tokens) pass.
# One git grep pass over tracked files replaces a per-file grep loop
# (which forks twice for every tracked file and stalls on Windows CI).
# Pathspec exclusions skip known binary formats; -I skips any remaining
# NUL-containing file. git grep prints path:line:text, so the same
# placeholder filter and unique filename extraction still apply.
secret_hits="$(git grep -IInE -- \
      '-----BEGIN [A-Z ]*PRIVATE KEY-----|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|(password|passwd|secret|api[_-]?key)[[:space:]]*[:=][[:space:]]*"[^"[:space:]]{7,}"' \
      -- . \
      ':(exclude)*.png' ':(exclude)*.jpg' ':(exclude)*.jpeg' \
      ':(exclude)*.gif' ':(exclude)*.ico' ':(exclude)*.ttf' \
      ':(exclude)*.otf' ':(exclude)*.zip' ':(exclude)*.gz' \
      ':(exclude)*.exe' ':(exclude)*.dll' ':(exclude)*.pyc' \
    2>/dev/null | grep -viE 'example|placeholder|changeme|your[-_]|xxxx|\*\*\*|test[-_]?only|dummy|redacted' \
    | cut -d: -f1 | sort -u || true)"

if [ -n "$secret_hits" ]; then
  echo "::error::Tracked text file(s) match an obvious secret shape:"
  printf '%s\n' "$secret_hits" | sed '/^$/d'
  violations=1
  echo "Fix: revoke/rotate the credential first — removing the text is not enough once it was pushed. Then remove the value from the working tree and rewrite history (e.g. git filter-repo) so no commit retains it, and force-push the rewritten history only with the repository owner's explicit approval."
fi

if [ "$violations" -ne 0 ]; then
  echo "Fix for tracked guarded paths: git rm --cached <path> (keep the working-tree file). If a guarded file was ever pushed, assume it is public: remove it and rewrite history with the repository owner's explicit approval."
  exit 1
fi
echo "hygiene: clean — no guarded path is tracked ($(printf '%s\n' "$tracked" | wc -l) tracked files checked)"
