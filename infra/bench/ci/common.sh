# shellcheck shell=bash
# Shared by the run_*.sh scripts, which source this file. Each of them tests one
# commit of one Frappe app on a new site, inside a disposable container.
#
# Exit status: 0 the gate passed, 1 the commit failed, 2 the environment failed
# and nothing was learned about the commit. In a workflow, the step output
# "environment" is "ok" for 0 and 1. It is missing if the job died early.
set -Eeuo pipefail

app=${FORGEZ_APP:?set FORGEZ_APP to the app name}
source_dir=${FORGEZ_SOURCE:-${GITHUB_WORKSPACE:?set FORGEZ_SOURCE to the checkout}}
sha=${FORGEZ_SHA:?set FORGEZ_SHA to the full commit to test}
test_seconds=${FORGEZ_TEST_SECONDS:-900}  # for the tests, and for each migration
limit=900                                  # for any other command
out=${FORGEZ_REPORT_DIR:-/tmp/forgez-report}

bench=/home/frappe/bench
ci=/opt/forgez/ci
versions=/opt/forgez/image.json
work=$(mktemp -d)
site="forge-${GITHUB_RUN_ID:-local}-${GITHUB_RUN_ATTEMPT:-1}-$(od -An -N4 -tx1 /dev/urandom | tr -d ' ').test"
phase=Provision

exec 3>&2  # the job log, also for a command whose own output goes elsewhere

say() { printf '\n== %s ==\n' "$1"; }

setup_failed() {
  echo "Environment failed in phase $phase: $1" >&3
  tail -n 60 "$work/setup.log" >&3 2>/dev/null || true
  exit 2
}

environment_ok() {
  if [[ -n ${GITHUB_OUTPUT:-} ]]; then echo "environment=ok" >>"$GITHUB_OUTPUT"; fi
}

code_failed() {
  echo "Bench verification failed: $1"
  environment_ok
  exit 1
}

dispose() {
  status=$?
  set +e
  trap - ERR
  pkill -KILL -u frappe
  mariadb-admin shutdown >/dev/null 2>&1
  rm -rf "$work" "$bench/sites/$site"
  exit "$status"
}

# Everything from the pull request runs as this user, without the job's variables.
as_frappe() {
  timeout --kill-after=10 "$limit" \
    runuser -u frappe -- env -i HOME=/home/frappe LANG=C.UTF-8 PATH="$PATH" "$@" 3>&-
}

in_site() { as_frappe bench --site "$site" "$@"; }

quietly() { "$@" >>"$work/setup.log" 2>&1; }

show() { tee "$1" | sed -u 's/^/| /'; }  # the prefix stops output from acting as a CI command

# Run a command whose failure is the commit's fault: app_step REASON COMMAND...
app_step() {
  local reason=$1
  shift
  "$@" 2>&1 | show "$work/step.log" || code_failed "$reason"
}

# Start the databases and make an empty site.
provision() {
  [[ $(id -u) == 0 && -f $versions ]] || setup_failed "this script only runs in the forge-bench image"
  [[ $app =~ ^[a-z][a-z0-9_]*$ ]] || setup_failed "bad app name"
  [[ $sha =~ ^[0-9a-f]{40}([0-9a-f]{24})?$ ]] || setup_failed "FORGEZ_SHA is not a full commit"
  if compgen -G "$bench/sites/*/site_config.json" >/dev/null || [[ -e $bench/apps/$app ]]; then
    setup_failed "the image has an app $app, or this Bench was already used"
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
}

# Clone the commit into the Bench. This leaves out anything else that is in the checkout.
fetch_app() {
  phase=Install
  [[ $(git -c safe.directory="$source_dir" -C "$source_dir" rev-parse HEAD) == "$sha" ]] ||
    setup_failed "the checkout is not at the commit to test"
  quietly as_frappe git -c safe.directory="$source_dir" -c safe.directory="$source_dir/.git" \
    clone --no-local "$source_dir" "apps/$app"
  {
    echo frappe
    (cd apps && printf '%s\n' * | grep -vxF -e frappe -e "$app") || true
    echo "$app"
  } >sites/apps.txt
}

# Put one version of the app's code in place, and make the site ready for it: the apps it
# needs are installed, and the setup wizard is complete, with a synthetic company.
use_version() {
  say "Use $app at $1"
  quietly as_frappe git -C "apps/$app" checkout --detach "$1"
  app_step "the app is not an installable package" as_frappe uv pip install \
    --python env/bin/python --offline --no-deps --no-build-isolation -e "apps/$app"
  quietly as_frappe uv pip check --python env/bin/python ||
    setup_failed "the image lacks a package this app needs; add it and rebuild"
  local required name
  # A broken hooks.py gives an empty list here, and then fails as the commit's fault.
  required=$(as_frappe env/bin/python "$ci/site_setup.py" required-apps "$app" 2>/dev/null) || required=
  for name in $required; do
    [[ $name =~ ^[a-z][a-z0-9_]*$ && -d apps/$name ]] ||
      setup_failed "the app requires $name, and this image does not have it"
    if [[ $name != frappe ]]; then quietly in_site install-app "$name"; fi
  done
  quietly as_frappe env -C sites ../env/bin/python "$ci/site_setup.py" complete-setup "$site"
}

install_app() {
  app_step "bench install-app failed" in_site install-app "$app"
  in_site list-apps >"$out/apps.txt" || code_failed "the site does not start with the app installed"
}

# Decide the result and stop: finish EXIT_STATUS REPORT_ARGUMENTS...
# Reads the test results from $results/junit.xml and the output from $out/tests.log.
finish() {
  local status=$1 result=0
  shift
  phase=Report
  say "Report"
  pkill -KILL -u frappe || true  # nothing from the app may still run while its results are read
  as_frappe cat "$results/junit.xml" >"$out/junit.xml" 2>/dev/null || true
  python3 -I "$ci/report.py" --app "$app" --sha "$sha" --site "$site" --exit-status "$status" \
    --directory "$out" --image-versions "$versions" "$@" || result=$?
  if [[ $result == 0 || $result == 1 ]]; then
    environment_ok
    exit "$result"
  fi
  exit 2
}
