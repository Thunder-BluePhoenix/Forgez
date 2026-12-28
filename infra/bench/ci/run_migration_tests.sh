#!/bin/bash
# Install the version of the app that the pull request starts from, move the site to the
# commit with "bench migrate", and check the data. common.sh explains the exit status.
source /opt/forgez/ci/common.sh
target=${FORGEZ_BASE_SHA:?set FORGEZ_BASE_SHA to a commit of the target branch}
# The first push to a new repository names no earlier commit. Then only check that it migrates.
if [[ $target != *[!0]* ]]; then target=${FORGEZ_SHA:-}; fi

patch_log() {
  mariadb --batch --skip-column-names "$database" -e 'SELECT patch FROM `tabPatch Log`' | sort
}

migration_tests() {
  as_frappe env -C sites ../env/bin/python "$ci/migration_tests.py" \
    "$1" "$site" "$results" "${tests[@]}"
}

provision
fetch_app
# Compare with the commit the branch started from, not with newer work on the target branch.
base=$(git -c safe.directory="$source_dir" -C "$source_dir" merge-base "$target" "$sha") ||
  setup_failed "the checkout does not have the history back to the target branch"
use_version "$base"
quietly in_site install-app "$app" ||
  setup_failed "the app cannot be installed at $base, where this branch started"
database=$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))["db_name"])' \
  "sites/$site/site_config.json")

phase=Execute
limit=$test_seconds
results=$(as_frappe mktemp -d)
# Only the tests this branch adds or changes. Older ones belong to migrations that are done.
changed=$(as_frappe git -C "apps/$app" diff --name-only --no-renames --diff-filter=d \
  "$base" "$sha" -- ':(glob)migration_tests/test_*.py')
tests=()
if [[ $changed ]]; then mapfile -t tests <<<"$changed"; fi
if ((${#tests[@]})); then
  quietly as_frappe bash -c 'git -C "$1" archive "$2" migration_tests | tar -x -C "$3"' - \
    "apps/$app" "$sha" "$results"
  say "Create the data to migrate"
  app_step "before_migrate failed on the old version" migration_tests seed
fi
patch_log >"$work/patches.before"

use_version "$sha"
say "Migrate"
app_step "bench migrate failed" in_site migrate
patch_log >"$work/patches.after"
say "Migrate again"
# The next deployment runs every after_migrate hook on the migrated site again.
app_step "bench migrate failed the second time" in_site migrate
in_site list-apps >"$out/apps.txt" || code_failed "the site does not start after the migration"

status=0
: >"$out/tests.log"
if ((${#tests[@]})); then
  say "Check the migrated data"
  migration_tests check 2>&1 | show "$out/tests.log" || status=$?
fi
comm -13 "$work/patches.before" "$work/patches.after" >"$out/patches.txt"
finish "$status" --migrated-from "$base" --tests "${#tests[@]}"
