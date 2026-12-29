#!/bin/bash
# The staging service, as the user that owns the Bench. Only root can read its tokens' file.
set -euo pipefail
set -a
# shellcheck disable=SC1091
source /etc/forgez-staging/staging.env
set +a
cp /etc/forgez-staging/staging.yaml /run/staging.yaml  # the folder itself is only for root
chmod 644 /run/staging.yaml
cd /srv/forgez
export HOME=/home/frappe USER=frappe LANG=C.UTF-8
exec setpriv --reuid=frappe --regid=frappe --init-groups \
  .venv/bin/python -m staging --config /run/staging.yaml "$@"
