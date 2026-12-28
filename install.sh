#!/bin/sh
# Install or update ForgeZ on this machine:
#   curl -fsSL https://raw.githubusercontent.com/Thunder-BluePhoenix/Forgez/main/install.sh | sudo bash
# It is safe to run again. FORGEZ_SOURCE and FORGEZ_REF choose another repository or branch.
set -eu

fail() {
	echo "ForgeZ setup stopped: $*" >&2
	exit 1
}

# In a function, so that an incomplete download, or an update of this file, cannot run half of it.
main() {
	source=${FORGEZ_SOURCE:-https://github.com/Thunder-BluePhoenix/Forgez.git}
	ref=${FORGEZ_REF:-main}
	home=/opt/forgez

	[ "$(id -u)" = 0 ] || fail "run it as root, with sudo"
	command -v apt-get >/dev/null && [ -d /run/systemd/system ] ||
		fail "it needs Ubuntu 26.04, or a similar system with apt and systemd"
	[ ! -e /etc/forgez/project.yaml ] || [ -e /etc/forgez/setup.env ] ||
		fail "this machine was set up by hand, so nothing was changed. Update it by hand too"

	echo "Getting ForgeZ. This takes a minute."
	export DEBIAN_FRONTEND=noninteractive
	log=$(mktemp)
	{ apt-get update && apt-get install -y --no-install-recommends ca-certificates git python3 python3-venv; } \
		>"$log" 2>&1 </dev/null || { tail -n 20 "$log" >&2; fail "apt-get did not work"; }
	rm -f "$log"
	python3 -c 'import sys; sys.exit(sys.version_info < (3, 13))' ||
		fail "it needs Python 3.13 or newer, which Ubuntu 26.04 has"

	# An update may change the database, so save it first.
	if [ -e /var/lib/forgez/data/forgez.db ]; then
		systemctl start forgez-backup || fail "the backup before the update did not work"
	fi
	[ -d "$home/.git" ] || git init -q "$home"
	git -C "$home" fetch -q "$source" "$ref" || fail "could not download ForgeZ"
	git -C "$home" checkout -q --detach FETCH_HEAD || fail "you changed files in $home, see above"

	[ -x "$home/.venv/bin/python" ] || python3 -m venv "$home/.venv"
	"$home/.venv/bin/pip" install -q --disable-pip-version-check "$home[discord]" </dev/null
	ln -sf "$home/.venv/bin/forgez" /usr/local/bin/forgez

	# With "curl | bash", standard input is this script. Questions need the terminal.
	if [ ! -t 0 ] && (: </dev/tty) 2>/dev/null; then
		exec /usr/local/bin/forgez setup "$@" </dev/tty
	fi
	exec /usr/local/bin/forgez setup "$@"
}

main "$@"
