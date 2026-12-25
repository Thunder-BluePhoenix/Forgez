#!/bin/bash
# Test one commit of one Frappe app on a new site, inside a disposable container.
#
# Exit status: 0 the tests passed, 1 the commit failed, 2 the environment failed
# and nothing was learned about the commit. In a workflow, the step output
# "environment" is "ok" for 0 and 1. It is missing if the job died early.
set -euo pipefail

app=${FORGEZ_APP:?set FORGEZ_APP to the app name}
source_dir=${FORGEZ_SOURCE:-${GITHUB_WORKSPACE:?set FORGEZ_SOURCE to the checkout}}
sha=${FORGEZ_SHA:?set FORGEZ_SHA to the full commit to test}
test_seconds=${FORGEZ_TEST_SECONDS:-900}
out=${FORGEZ_REPORT_DIR:-/tmp/forgez-report}

bench=/home/frappe/bench
versions=/opt/forgez/image.json
work=$(mktemp -d)
site="forge-${GITHUB_RUN_ID:-local}-${GITHUB_RUN_ATTEMPT:-1}-$(od -An -N4 -tx1 /dev/urandom | tr -d ' ').test"
phase=Provision

say() { printf '\n== %s ==\n' "$1"; }

setup_failed() {
  echo "Environment failed in phase $phase: $1" >&2
  if [[ -s $work/setup.log ]]; then tail -n 60 "$work/setup.log" >&2; fi
  exit 2
}

dispose() {
  status=$?
  set +e
  pkill -KILL -u frappe
  mariadb-admin shutdown >/dev/null 2>&1
  rm -rf "$work" "$bench/sites/$site"
  exit "$status"
}

# Everything from the pull request runs as this user, without the job's variables.
as_frappe() {
  runuser -u frappe -- env -i HOME=/home/frappe LANG=C.UTF-8 PATH="$PATH" "$@"
}

in_site() { as_frappe bench --site "$site" "$@"; }

quietly() { "$@" >>"$work/setup.log" 2>&1; }

# --- Provision -------------------------------------------------------------
[[ $(id -u) == 0 && -f $versions ]] || setup_failed "this script only runs in the forge-bench image"
[[ $app =~ ^[a-z][a-z0-9_]*$ && $app != frappe ]] || setup_failed "bad app name"
[[ $sha =~ ^[0-9a-f]{40}([0-9a-f]{24})?$ ]] || setup_failed "FORGEZ_SHA is not a full commit"
if compgen -G "$bench/sites/*/site_config.json" >/dev/null || [[ -e $bench/apps/$app ]]; then
  setup_failed "this Bench was already used; every job needs a new container"
fi
trap dispose EXIT
trap 'exit 143' TERM INT
trap 'setup_failed "a command failed on line $LINENO"' ERR
mkdir -p "$out"
cd "$bench"

say "Provision $site"
install -d -o mysql -g mysql /run/mysqld "$work/db"
chmod 755 "$work"
quietly mariadb-install-db --user=mysql --datadir="$work/db" --skip-test-db
mariadbd --user=mysql --datadir="$work/db" --bind-address=127.0.0.1 --skip-log-bin \
  --innodb-flush-log-at-trx-commit=0 >>"$work/setup.log" 2>&1 &
for _ in {1..120}; do
  if mariadb-admin ping >/dev/null 2>&1; then break; fi
  sleep 0.5
done
mariadb-admin ping >/dev/null
for name in cache queue; do
  quietly as_frappe redis-server "config/redis_$name.conf" --daemonize yes
done

# --- Prepare ---------------------------------------------------------------
phase=Prepare
password=$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n')
mariadb -e "CREATE USER provision@'%' IDENTIFIED BY '$password';
            GRANT ALL ON *.* TO provision@'%' WITH GRANT OPTION"
quietly as_frappe bench new-site "$site" --db-root-username provision \
  --db-root-password "$password" --admin-password "$password"
# The app under test never gets a database administrator.
mariadb -e "DROP USER provision@'%'"
quietly in_site set-config allow_tests 1
quietly in_site set-config mute_emails 1
quietly in_site set-config pause_scheduler 1

# --- Install ---------------------------------------------------------------
phase=Install
say "Install $app at $sha"
[[ $(git -c safe.directory="$source_dir" -C "$source_dir" rev-parse HEAD) == "$sha" ]] ||
  setup_failed "the checkout is not at the commit to test"
# A clone of the commit leaves out anything else that is in the checkout.
quietly as_frappe git -c safe.directory="$source_dir" -c safe.directory="$source_dir/.git" \
  clone --no-local "$source_dir" "apps/$app"
quietly as_frappe git -C "apps/$app" checkout --detach "$sha"

trap - ERR
set +e
code_failed() {
  echo "Bench verification failed: $1"
  if [[ -n ${GITHUB_OUTPUT:-} ]]; then echo "environment=ok" >>"$GITHUB_OUTPUT"; fi
  exit 1
}
show() { tee "$1" | sed -u 's/^/| /'; }  # the prefix stops output from acting as a CI command

as_frappe uv pip install --python env/bin/python --offline --no-deps --no-build-isolation \
  -e "apps/$app" 2>&1 | show "$work/install.log"
((PIPESTATUS[0] == 0)) || code_failed "the app is not an installable package"
quietly as_frappe uv pip check --python env/bin/python ||
  setup_failed "the image lacks a package this app needs; add it and rebuild"
printf 'frappe\n%s\n' "$app" >sites/apps.txt
in_site install-app "$app" 2>&1 | show "$work/install.log"
((PIPESTATUS[0] == 0)) || code_failed "bench install-app failed"
in_site list-apps >"$out/apps.txt" || code_failed "the site does not start with the app installed"

# --- Execute ---------------------------------------------------------------
phase=Execute
say "Test $app"
results=$(as_frappe mktemp -d)
timeout --kill-after=10 "$test_seconds" \
  runuser -u frappe -- env -i HOME=/home/frappe LANG=C.UTF-8 PATH="$PATH" \
  bench --site "$site" run-tests --app "$app" --junit-xml-output "$results/junit.xml" \
  2>&1 | show "$out/tests.log"
status=${PIPESTATUS[0]}
pkill -KILL -u frappe  # nothing from the app may still run while its results are read
as_frappe cat "$results/junit.xml" >"$out/junit.xml" 2>/dev/null

# --- Report ----------------------------------------------------------------
phase=Report
say "Report"
python3 -I /opt/forgez/ci/report.py --app "$app" --sha "$sha" --site "$site" \
  --exit-status "$status" --directory "$out" --image-versions "$versions"
result=$?
case $result in
  0 | 1) if [[ -n ${GITHUB_OUTPUT:-} ]]; then echo "environment=ok" >>"$GITHUB_OUTPUT"; fi ;;
  *) exit 2 ;;
esac
exit "$result"
