#!/bin/bash
# Start the site with the app and run the app's browser tests against it, in Chromium.
# common.sh explains the exit status.
source /opt/forgez/ci/common.sh
url=http://localhost:8000

in_background() {
  limit=0 as_frappe "$@" >>"$work/server.log" 2>&1 &
}

provision
fetch_app
use_version "$sha"
[[ -d apps/$app/browser_tests ]] || code_failed "the commit has no browser_tests directory"
install_app
app_step "bench build failed" as_frappe bench build --production --force --app "$app"

phase=Execute
say "Start the site"
quietly as_frappe bench use "$site"  # what "localhost" means to the realtime service
# Without a proxy in front, pages find the realtime service only in this mode.
in_background env DEV_SERVER=1 bench --site "$site" serve --port 8000 --noreload
in_background node apps/frappe/socketio.js
in_background bench worker --queue short,default,long
for _ in {1..120}; do
  if curl -fs -o /dev/null "$url/api/method/ping"; then break; fi
  sleep 0.5
done
if ! curl -fs -o /dev/null "$url/api/method/ping"; then
  show /dev/null <"$work/server.log"
  code_failed "the site does not answer with the app installed"
fi

say "Test $app in a browser"
results=$(as_frappe mktemp -d)
status=0
limit=$test_seconds as_frappe env FORGEZ_ADMIN_PASSWORD="$password" PLAYWRIGHT_BROWSERS_PATH="$PLAYWRIGHT_BROWSERS_PATH" \
  PYTHONPATH="$ci" /opt/forgez/browser/bin/pytest -c "$ci/pytest.ini" --base-url "$url" \
  --rootdir "apps/$app" --output "$results/output" --junit-xml "$results/junit.xml" \
  "apps/$app/browser_tests" 2>&1 | show "$out/tests.log" || status=$?
if [[ $status != 0 ]]; then
  say "Site output"
  grep -vE '" [0-9]{3} -$|^[^ ]+ [^ ]+ (Worker|\*\*\*|Result is kept)' "$work/server.log" |
    tail -n 40 | show /dev/null || true
fi
finish "$status"
