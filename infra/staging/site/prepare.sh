#!/bin/bash
# Make the site if there is none yet, or put it into a new container, and then start everything.
set -euo pipefail
log=/data/prepare.log
exec 3>&1
trap '[[ $? == 0 ]] || { tail -n 40 "$log"; echo "The staging site is not ready"; } >&3' EXIT
: >"$log"
site=${FORGEZ_SITE:?} port=${FORGEZ_PORT:?}
bench=/home/frappe/bench
cd "$bench"

as_frappe() { runuser -u frappe -- env HOME=/home/frappe USER=frappe LANG=C.UTF-8 "$@"; }
quietly() { "$@" >>"$log" 2>&1; }  # they draw progress bars
in_site() { quietly as_frappe bench --site "$site" "$@"; }

for _ in {1..120}; do
  if mariadb-admin ping >/dev/null 2>&1; then break; fi
  sleep 1
done
mariadb-admin ping >/dev/null

new_container=
if [[ ! -L sites/$site ]]; then
  ln -s /data/site "sites/$site"
  new_container=yes
fi

if [[ ! -e /data/site-made ]]; then
  echo "Making the site $site"
  find /data/site -mindepth 1 -delete  # what an interrupted first start left
  password=$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n')
  mariadb -e "DROP DATABASE IF EXISTS staging; DROP USER IF EXISTS staging@localhost;
              CREATE OR REPLACE USER provision@'%' IDENTIFIED BY '$password';
              GRANT ALL ON *.* TO provision@'%' WITH GRANT OPTION"
  quietly as_frappe bench new-site "$site" --force --db-name staging --db-root-username provision \
    --db-root-password "$password" --admin-password "$(cat /etc/forgez-staging/admin-password)"
  mariadb -e "DROP USER provision@'%'"  # merged code never gets a database administrator
  in_site set-config mute_emails 1
  in_site set-config host_name "http://localhost:$port"
  if [[ -d apps/erpnext ]]; then in_site install-app erpnext; fi
  quietly as_frappe env -C sites ../env/bin/python /opt/forgez/ci/site_setup.py complete-setup "$site"
  in_site set-config forgez_staging 1
  touch /data/site-made
elif [[ -n $new_container ]]; then
  echo "Moving the site to this container"
  # If this fails, the site stays in maintenance mode, and the next merge can still repair it.
  quietly /opt/forgez/site/service.sh --rebuild || {
    tail -n 40 "$log"
    echo "The site could not be moved to this container"
  }
fi

supervisorctl start nginx "bench:*" staging
touch /run/forgez-ready
echo "The staging site is ready"
