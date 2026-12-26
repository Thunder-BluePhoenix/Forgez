#!/bin/bash
# Run the app's own test suite. common.sh explains the exit status.
source /opt/forgez/ci/common.sh

provision
fetch_app
use_version "$sha"
install_app

phase=Execute
say "Test $app"
results=$(as_frappe mktemp -d)
status=0
limit=$test_seconds in_site run-tests --app "$app" --junit-xml-output "$results/junit.xml" \
  2>&1 | show "$out/tests.log" || status=$?
finish "$status"
