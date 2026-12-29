#!/bin/bash
# The container's first process. It puts the settings and the database in place and starts
# supervisor, which starts prepare.sh.
set -euo pipefail
site=${FORGEZ_SITE:?} port=${FORGEZ_PORT:?}

rm -f /run/forgez-ready
chmod 755 /data
install -d -o mysql -g mysql /run/mysqld /data/db
install -d -o frappe -g frappe -m 750 /data/site
install -d -o frappe -g frappe -m 700 /data/service
if [[ ! -d /data/db/data ]]; then
  rm -rf /data/db/new
  mariadb-install-db --user=mysql --datadir=/data/db/new --skip-test-db >/dev/null
  mv /data/db/new /data/db/data
fi
usermod --append --groups frappe www-data  # nginx sends the site's public files itself
chmod 755 /home/frappe
sed -e "s/@SITE@/$site/" -e "s/@PORT@/$port/" /opt/forgez/site/nginx.conf >/etc/nginx/nginx.conf

supervisord -c /opt/forgez/site/supervisord.conf &
supervisor=$!
# A deployment restarts the site's processes, which supervisor refuses once it is stopping itself.
# So let the staging service end first.
trap 'supervisorctl stop staging || true; kill -TERM $supervisor' TERM INT
while kill -0 $supervisor 2>/dev/null; do wait $supervisor || true; done
