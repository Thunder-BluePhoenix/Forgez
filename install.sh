#!/bin/sh
# Install or update ForgeZ.
#   Ubuntu:  curl -fsSL https://raw.githubusercontent.com/Thunder-BluePhoenix/Forgez/main/install.sh | sudo bash
#   macOS:   the same without sudo. It makes a small Ubuntu virtual machine and installs ForgeZ there.
#   Windows: see install.ps1.
# It is safe to run again. FORGEZ_SOURCE and FORGEZ_REF choose another repository or branch.
set -eu

fail() {
	echo "ForgeZ setup stopped: $*" >&2
	exit 1
}

# With "curl | bash", standard input is this script. Questions need the terminal.
has_terminal() {
	(: </dev/tty) 2>/dev/null
}

linux() {
	source=${FORGEZ_SOURCE:-https://github.com/Thunder-BluePhoenix/Forgez.git}
	home=/opt/forgez

	[ "$(id -u)" = 0 ] || fail "run it as root, with sudo"
	command -v apt-get >/dev/null && [ -d /run/systemd/system ] ||
		fail "it needs Ubuntu 26.04, or a similar system with apt and systemd"
	[ ! -e /etc/forgez/project.yaml ] || [ -e /etc/forgez/setup.env ] ||
		fail "this machine was set up by hand, so nothing was changed. Update it by hand too"

	echo "Getting ForgeZ. This takes a minute."
	export DEBIAN_FRONTEND=noninteractive
	log=$(mktemp)
	# A new machine may still be installing its first updates, so wait for that.
	wait="-o DPkg::Lock::Timeout=600"
	# shellcheck disable=SC2086
	{ apt-get $wait update &&
		apt-get $wait install -y --no-install-recommends ca-certificates git python3 python3-venv; } \
		>"$log" 2>&1 </dev/null || { tail -n 20 "$log" >&2; fail "apt-get did not work"; }
	rm -f "$log"
	python3 -c 'import sys; sys.exit(sys.version_info < (3, 13))' ||
		fail "it needs Python 3.13 or newer, which Ubuntu 26.04 has"

	# An update may change the database, so save it first.
	if [ -e /var/lib/forgez/data/forgez.db ]; then
		systemctl start forgez-backup || fail "the backup before the update did not work"
	fi
	for project in /etc/forgez/projects/*/; do
		[ -d "$project" ] || continue
		project=$(basename "$project")
		[ ! -e "/var/lib/forgez-$project/data/forgez.db" ] || systemctl start "forgez-backup@$project" ||
			fail "the backup of $project before the update did not work"
	done
	[ -d "$home/.git" ] || git init -q "$home"
	git -C "$home" fetch -q "$source" "$ref" || fail "could not download ForgeZ"
	git -C "$home" checkout -q --detach FETCH_HEAD || fail "you changed files in $home, see above"

	[ -x "$home/.venv/bin/python" ] || python3 -m venv "$home/.venv"
	# Only the packages in the lock file, and only with the checksums in it.
	"$home/.venv/bin/pip" install -q --disable-pip-version-check --require-hashes \
		-r "$home/requirements.lock" </dev/null || fail "could not install the Python packages"
	"$home/.venv/bin/pip" install -q --disable-pip-version-check --no-deps --no-build-isolation \
		"$home" </dev/null || fail "could not install ForgeZ's own package"
	ln -sf "$home/.venv/bin/forgez" /usr/local/bin/forgez

	if [ ! -t 0 ] && has_terminal; then
		exec /usr/local/bin/forgez setup "$@" </dev/tty
	fi
	exec /usr/local/bin/forgez setup "$@"
}

# ForgeZ needs Linux for its sandbox, its services and its tests, so a Mac runs it in a
# virtual machine made with Lima. Everything is in ~/.forgez, and no administrator is needed.
macos() {
	folder=$HOME/.forgez
	version=2.3.2
	export LIMA_HOME="$folder/vm"
	lima="$folder/lima-$version/bin/limactl"

	[ "$(id -u)" != 0 ] || fail "on a Mac, run it without sudo"
	system=$(sw_vers -productVersion)
	major=${system%%.*}
	case "$(uname -m)" in
	arm64)
		[ "$major" -ge 14 ] || fail "it needs macOS 14 or newer, and this is $system"
		digest=40fcf4757d218735382c25ac69b82eb6cff87e85f55eb476352372080d92cf51 ;;
	x86_64)
		# Older versions cannot start this Ubuntu on Intel: lima-vm/lima#3334
		[ "$major" -ge 16 ] || case "$system" in 15.[5-9]*) ;; *) false ;; esac ||
			fail "on an Intel Mac it needs macOS 15.5 or newer, and this is $system"
		digest=ee8fdd7001c04ae27056b212cef451a5453fa9533858a2d74773dc8a179f9f6f ;;
	*) fail "there is no build for $(uname -m)" ;;
	esac

	if [ ! -d "$LIMA_HOME/forgez" ]; then
		[ "$(sysctl -n hw.memsize)" -ge 16000000000 ] ||
			fail "it needs a Mac with 16 GB of memory, because the tests alone may use 4 GB"
		free=$(df -g "$HOME" | awk 'NR == 2 { print $4 }')
		[ "$free" -ge 40 ] || fail "it needs 40 GB of free disk, and this Mac has $free GB"
		for port in 3000 3001; do
			! lsof -nP -iTCP:$port -sTCP:LISTEN >/dev/null 2>&1 ||
				fail "another program on this Mac uses port $port, which ForgeZ needs"
		done
	fi
	if [ ! -x "$lima" ]; then
		echo "Getting Lima, which runs the virtual machine."
		mkdir -p "$folder/lima-$version"
		file="$folder/lima.tar.gz"
		curl -fsSL -o "$file" "https://github.com/lima-vm/lima/releases/download/v$version/lima-$version-Darwin-$(uname -m).tar.gz" ||
			fail "could not download Lima"
		echo "$digest  $file" | shasum -a 256 -c - >/dev/null ||
			fail "the download of Lima is not the expected file"
		tar -xzf "$file" -C "$folder/lima-$version"
		rm "$file"
	fi

	echo "Starting the virtual machine. The first time takes a few minutes."
	if [ -d "$LIMA_HOME/forgez" ]; then
		"$lima" start --tty=false forgez </dev/null || fail "the virtual machine did not start"
	else
		# No folder of the Mac is shared with it, and only the two web pages leave it.
		"$lima" start --tty=false --name=forgez --cpus=4 --memory=8 --disk=80 \
			--mount-none --containerd=none \
			--set '.portForwards = [{"guestPort": 3000}, {"guestPort": 3001}, {"guestIP": "0.0.0.0", "guestIPMustBeZero": false, "proto": "any", "ignore": true}]' \
			template:ubuntu-26.04 </dev/null || fail "the virtual machine did not start"
	fi
	"$lima" autostart enable forgez </dev/null ||
		echo "It will not start by itself when you log in. Use: forgez start"

	mkdir -p "$folder/bin"
	cat >"$folder/bin/forgez" <<-END
		#!/bin/sh
		# Runs ForgeZ in its virtual machine. Made by install.sh.
		export LIMA_HOME="$LIMA_HOME"
		lima="$lima"
		case "\${1:-}" in
		start | stop) exec "\$lima" "\$1" --tty=false forgez ;;
		esac
		exec "\$lima" shell --start --workdir / forgez sudo FORGEZ_COMMAND=forgez forgez "\$@"
	END
	chmod +x "$folder/bin/forgez"
	command=$folder/bin/forgez
	for place in /opt/homebrew/bin /usr/local/bin "$HOME/.local/bin"; do
		case ":$PATH:" in *":$place:"*) ;; *) continue ;; esac
		if [ -d "$place" ] && [ -w "$place" ] && ln -sf "$folder/bin/forgez" "$place/forgez"; then
			command=forgez
			break
		fi
	done

	input=/dev/null
	if has_terminal; then input=/dev/tty; fi
	"$lima" shell --workdir / forgez sudo \
		FORGEZ_COMMAND="$command" FORGEZ_REF="$ref" FORGEZ_OWNER="${FORGEZ_OWNER:-}" \
		sh -c "curl -fsSL $script | bash -s -- $*" <$input
	echo "On this Mac, the command is: $command"
}

# In a function, so that an incomplete download, or an update of this file, cannot run half of it.
main() {
	ref=${FORGEZ_REF:-main}
	script=https://raw.githubusercontent.com/Thunder-BluePhoenix/Forgez/$ref/install.sh
	case "$(uname -s)" in
	Linux) linux "$@" ;;
	Darwin) macos "$@" ;;
	*) fail "it runs on Ubuntu, macOS and Windows. On Windows, use install.ps1" ;;
	esac
}

main "$@"
