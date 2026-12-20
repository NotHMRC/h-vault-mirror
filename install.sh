#!/bin/sh
# h-vault-mirror installer. Run it again any time to update; your downloaded files are kept.
#   curl -fsSL https://raw.githubusercontent.com/NotHMRC/h-vault-mirror/main/install.sh | sh
# Needs Linux with systemd. Uses podman (it offers to install it). Remove it all with uninstall.sh.
# Where the files go is picked on the setup page (the default is /srv/h-vault-mirror; HVM_DATA_DIR=/path changes the
# default folder for the first install). The mirror only ever sees its own folder on the drive picked; a small host helper
# (/usr/local/lib/h-vault-mirror/host.sh, run by systemd timers) lists the drives and does the move.
# HVM_LAN=10.0.0.0/24,... always trusts those networks for the setup page (for odd setups; attached private networks and
# a home router's own public-numbered network are found automatically).
# The setup page's port: HVM_PORT=8450 asks for one; if it's taken, the first free port from 8450 to 8499 is used.
# Unattended: HVM_YES=1 (default answers), HVM_NO_FIREWALL=1 (don't open ports).
# HVM_BIND=127.0.0.1 keeps its ports off the internet (servers without a firewall, behind your own web server).
# HVM_SOURCE=/path uses a local copy of the source; HVM_BUILD=1 builds the container here instead of downloading it.
set -eu
UPDATING=

REPO_TARBALL="https://github.com/NotHMRC/h-vault-mirror/archive/refs/heads/main.tar.gz"
APP_DIR=/opt/h-vault-mirror
NAME=h-vault-mirror
IMAGE=localhost/h-vault-mirror
PUBLISHED=ghcr.io/nothmrc/h-vault-mirror
PORT=8450

say() { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m %s\n' "$*"; }
die() { printf '\033[1;31mxx\033[0m %s\n' "$*" >&2; exit 1; }
# Questions read from the terminal (when piped from curl, the script itself is on stdin). With no terminal, or with
# HVM_YES=1, every question takes its default answer.
ask() {
	reply=""
	if [ "${HVM_YES:-}" != 1 ] && { : >/dev/tty; } 2>/dev/null; then
		printf '%s ' "$1" >/dev/tty
		read -r reply </dev/tty || reply=""
	fi
	[ -n "$reply" ] || reply="$2"
}

[ "$(uname -s)" = Linux ] || die "This installer is for Linux. On a NAS, use compose.yml instead (see the README)."
command -v systemctl >/dev/null || die "This needs systemd. On a NAS, use compose.yml instead (see the README)."
if [ "$(id -u)" -eq 0 ]; then SUDO=""; else
	command -v sudo >/dev/null || die "Run this as root, or install sudo."
	SUDO="sudo"
	say "Some steps need root; sudo may ask for your password."
fi

# ---- podman ----
if ! command -v podman >/dev/null; then
	ask "Podman isn't installed. It runs the mirror in a container. Install it now? [Y/n]" y
	case "$reply" in [Nn]*) die "Podman is needed. Install it, then run this again." ;; esac
	if command -v apt-get >/dev/null; then $SUDO apt-get update -q && $SUDO apt-get install -y -q podman
	elif command -v dnf >/dev/null; then $SUDO dnf install -y -q podman
	elif command -v zypper >/dev/null; then $SUDO zypper -n install podman
	elif command -v pacman >/dev/null; then $SUDO pacman -S --noconfirm podman
	elif command -v apk >/dev/null; then $SUDO apk add podman
	else die "Couldn't find a package manager I know. Install podman yourself, then run this again."; fi
	command -v podman >/dev/null || die "Podman still isn't installed."
fi
say "Using $(podman --version)"

# ---- where the files go ----
case "${HVM_BIND:-}" in *[!0-9a-fA-F.:]*) die "HVM_BIND must be an IP address" ;; esac
case "${HVM_LAN:-}" in *[!0-9a-fA-F.:/,]*) die "HVM_LAN must be comma-separated networks like 192.168.1.0/24" ;; esac
STORE=""
AUTO_UPDATE=""
if [ -f "$APP_DIR/install.env" ]; then
	# An HVM_BIND or HVM_LAN given now wins; otherwise keep the one saved by the first install
	bind_now="${HVM_BIND:-}"
	lan_now="${HVM_LAN:-}"
	HVM_LAN=""
	. "$APP_DIR/install.env"
	HVM_BIND="${bind_now:-${HVM_BIND:-}}"
	HVM_LAN="${lan_now:-${HVM_LAN:-}}"
	say "Updating. Files stay in $DATA_DIR"
	UPDATING=1
else
	DATA_DIR="${HVM_DATA_DIR:-/srv/h-vault-mirror}"
	case "$DATA_DIR" in /*) ;; *) die "HVM_DATA_DIR must be a full path, starting with /" ;; esac
	case "$DATA_DIR" in *[\'\"\ ]*) die "Pick a path without spaces or quotes" ;; esac
	PORT="${HVM_PORT:-8450}"
	case "$PORT" in ''|*[!0-9]*) die "HVM_PORT must be a number" ;; esac
	{ [ "$PORT" -ge 1024 ] && [ "$PORT" -le 65535 ] && [ "$PORT" != 8451 ] && [ "$PORT" != 8459 ]; } ||
		die "HVM_PORT must be between 1024 and 65535, other than 8451 and 8459 (the mirror uses those inside)"
fi
# A port taken by something other than our own container: take the first free one from 8450 to 8499
if command -v ss >/dev/null && ! $SUDO podman container exists "$NAME" 2>/dev/null; then
	if ss -Htln "sport = :$PORT" 2>/dev/null | grep -q .; then
		old=$PORT
		for p in $(seq 8450 8499); do
			[ "$p" != 8451 ] && [ "$p" != 8459 ] || continue
			if ! ss -Htln "sport = :$p" 2>/dev/null | grep -q .; then PORT=$p; break; fi
		done
		[ "$PORT" != "$old" ] || die "Ports 8450 to 8499 are all in use. Free one up, or set HVM_PORT."
		say "Port $old is in use here, so the setup page will use port $PORT"
	fi
fi
# ---- automatic updates ----
# HVM_AUTO_UPDATE=1 or 0 decides without asking. Otherwise the answer from last time, or ask. Off for a container built
# here (HVM_BUILD), or the first update would swap it for the published one.
case "${HVM_AUTO_UPDATE:-}" in
	1) AUTO_UPDATE=yes ;;
	0) AUTO_UPDATE=no ;;
	'')
		if [ -n "${HVM_BUILD:-}" ]; then AUTO_UPDATE=no
		elif [ -z "$AUTO_UPDATE" ]; then
			ask "Install new versions automatically (recommended)? It checks every hour. [Y/n]" y
			case "$reply" in [Nn]*) AUTO_UPDATE=no ;; *) AUTO_UPDATE=yes ;; esac
		fi ;;
	*) die "HVM_AUTO_UPDATE must be 1 or 0" ;;
esac
$SUDO mkdir -p "$DATA_DIR" "$APP_DIR"
free=$(df -Pk "$DATA_DIR" | awk 'NR==2 {printf "%.0f", $4/1048576}')
say "Free space in $DATA_DIR: ${free} GB (you pick the drive and how much to download on the setup page)"

# ---- the program ----
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
if [ -n "${HVM_SOURCE:-}" ]; then
	cp -r "$HVM_SOURCE"/. "$tmp/src"        # for testing a local copy
else
	say "Downloading h-vault-mirror"
	mkdir "$tmp/dl"
	curl -fsSL "$REPO_TARBALL" | tar -xz -C "$tmp/dl"
	mv "$tmp"/dl/* "$tmp/src"          # GitHub names the folder h-vault-mirror-main
fi
$SUDO rm -rf "$APP_DIR/src"
$SUDO cp -r "$tmp/src" "$APP_DIR/src"
# The ready-made image is quickest (a Pi Zero takes a while to build it); build it here if that's not possible
tag=""
if [ -z "${HVM_BUILD:-}" ]; then
	for t in stable latest; do              # the newest release; failing that, the newest build
		if $SUDO podman pull -q "$PUBLISHED:$t" >/dev/null 2>&1; then tag=$t; break; fi
	done
fi
if [ -n "$tag" ]; then
	say "Downloaded the ready-made container"
	$SUDO podman tag "$PUBLISHED:$tag" "$IMAGE"
else
	say "Building the container (a few minutes; up to half an hour on a Pi Zero)"
	$SUDO podman build -q -t "$IMAGE" "$APP_DIR/src" >/dev/null
fi

# ---- run it ----
$SUDO systemctl disable --now "$NAME-update.timer" >/dev/null 2>&1 || true
$SUDO systemctl stop "$NAME-update.service" 2>/dev/null || true
$SUDO rm -f "$APP_DIR/update-failed"
$SUDO systemctl stop "$NAME" 2>/dev/null || true
$SUDO podman rm -f "$NAME" >/dev/null 2>&1 || true
# The container only ever gets /data, plus /store (one drive's own h-vault-mirror folder) if a drive other than the main
# one was picked on the setup page. The host helper (host/host.sh) lists the drives, moves the files when the drive
# changes, and builds the `podman create` line, from install.env, so there is one copy of it.
HELPER_DIR=/usr/local/lib/h-vault-mirror
$SUDO mkdir -p "$HELPER_DIR" "$DATA_DIR/run"
$SUDO chmod 700 "$DATA_DIR/run"
$SUDO install -m 0755 -o root -g root "$APP_DIR/src/host/host.sh" "$HELPER_DIR/host.sh"
# The app only offers drives of 20 GB or more with 1 GB free. Not checked on an update: a mirror whose drive has filled
# up must still be able to update.
if [ -z "$UPDATING" ]; then
	printf "DATA_DIR='%s'\nPORT='%s'\nHVM_BIND=''\nHVM_LAN=''\nSTORE=''\n" "$DATA_DIR" "$PORT" >"$tmp/env"
	$SUDO env HVM_ENV="$tmp/env" sh "$HELPER_DIR/host.sh" drives
	grep -q '"path"' "$DATA_DIR/run/drives.json" 2>/dev/null ||
		die "None of the drives are supported for installation: the mirror needs a drive of at least 20 GB with at least 1 GB free."
fi
$SUDO tee "$APP_DIR/install.env" >/dev/null <<EOF
DATA_DIR='$DATA_DIR'
PORT='$PORT'
HVM_BIND='${HVM_BIND:-}'
HVM_LAN='${HVM_LAN:-}'
STORE='${STORE:-}'
AUTO_UPDATE='$AUTO_UPDATE'
EOF
$SUDO sh "$HELPER_DIR/host.sh" create
$SUDO tee /etc/systemd/system/$NAME.service >/dev/null <<EOF
[Unit]
Description=H-VAULT mirror (h-vault-mirror)
Wants=network-online.target
After=network-online.target

[Service]
ExecStart=/usr/bin/env podman start -a $NAME
ExecStop=/usr/bin/env podman stop -t 20 $NAME
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
$SUDO tee /etc/systemd/system/$NAME-drives.service >/dev/null <<EOF
[Unit]
Description=h-vault-mirror: list the drives it may use

[Service]
Type=oneshot
ExecStart=/bin/sh $HELPER_DIR/host.sh drives
EOF
$SUDO tee /etc/systemd/system/$NAME-drives.timer >/dev/null <<EOF
[Unit]
Description=h-vault-mirror: refresh the drive list every minute

[Timer]
OnBootSec=15s
OnUnitActiveSec=1min
AccuracySec=5s

[Install]
WantedBy=timers.target
EOF
$SUDO tee /etc/systemd/system/$NAME-apply.service >/dev/null <<EOF
[Unit]
Description=h-vault-mirror: move the files to the drive asked for

[Service]
Type=oneshot
TimeoutStartSec=infinity
ExecStart=/bin/sh $HELPER_DIR/host.sh apply
EOF
$SUDO tee /etc/systemd/system/$NAME-apply.path >/dev/null <<EOF
[Unit]
Description=h-vault-mirror: watch for a request to change drive

[Path]
PathExists=$DATA_DIR/run/storage-request

[Install]
WantedBy=multi-user.target
EOF
$SUDO tee /etc/systemd/system/$NAME-update.service >/dev/null <<EOF
[Unit]
Description=h-vault-mirror: install the newest release
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
TimeoutStartSec=infinity
ExecStart=/bin/sh $HELPER_DIR/host.sh update
EOF
$SUDO tee /etc/systemd/system/$NAME-update.timer >/dev/null <<EOF
[Unit]
Description=h-vault-mirror: look for a new release every hour

[Timer]
OnCalendar=hourly
RandomizedDelaySec=50min
Persistent=true

[Install]
WantedBy=timers.target
EOF
$SUDO systemctl daemon-reload
if [ "$AUTO_UPDATE" = yes ]; then
	$SUDO systemctl enable --now "$NAME-update.timer" >/dev/null 2>&1
	say "Automatic updates are on. To turn them off, run this again with HVM_AUTO_UPDATE=0"
fi
$SUDO systemctl enable --now "$NAME-drives.timer" "$NAME-apply.path" >/dev/null 2>&1
$SUDO systemctl start "$NAME-drives.service" || true
$SUDO systemctl enable --now "$NAME" >/dev/null 2>&1

# ---- firewall: the setup page port, and 80/443 for a public mirror ----
if [ "${HVM_NO_FIREWALL:-}" = 1 ]; then
	say "Leaving the firewall alone (HVM_NO_FIREWALL=1)"
elif command -v firewall-cmd >/dev/null && $SUDO firewall-cmd --state >/dev/null 2>&1; then
	for p in $PORT 80 443; do $SUDO firewall-cmd -q --permanent --add-port=$p/tcp; done
	$SUDO firewall-cmd -q --reload
	say "Opened ports $PORT, 80 and 443 in firewalld"
elif command -v ufw >/dev/null && $SUDO ufw status 2>/dev/null | grep -q active; then
	for p in $PORT 80 443; do $SUDO ufw allow $p/tcp >/dev/null; done
	say "Opened ports $PORT, 80 and 443 in ufw"
fi

ip=$(ip route get 1.1.1.1 2>/dev/null | awk '{for (i=1;i<NF;i++) if ($i=="src") print $(i+1)}' | head -n1)
sleep 3
if $SUDO systemctl is-active -q "$NAME" && [ -n "${HVM_BIND:-}" ]; then
	say "Running, on $HVM_BIND only. To reach the setup page from your computer, tunnel to it:"
	printf '\n    ssh -L %s:127.0.0.1:%s %s@%s\n    then open http://127.0.0.1:%s/\n\n' "$PORT" "$PORT" "$(id -un)" "${ip:-<this server>}" "$PORT"
elif $SUDO systemctl is-active -q "$NAME"; then
	url="http://${ip:-<this box>}:$PORT/"
	say "Running. Finish setting it up from a phone or computer on this network:"
	printf '\n    %s\n' "$url"
	# Easier to type: the box's own name, if it announces itself on the network (avahi/mDNS, on by default on Pi OS)
	if systemctl is-active -q avahi-daemon 2>/dev/null; then
		printf '    http://%s.local:%s/\n' "$(hostname -s)" "$PORT"
	fi
	printf '\n'
	# Or scan this with a phone
	[ -n "$ip" ] && $SUDO podman run --rm --network none --entrypoint python3 "$IMAGE" -c \
		"import segno,sys; segno.make(sys.argv[1], error='l').terminal(compact=True)" "$url" 2>/dev/null || true
else
	warn "It didn't start. See: sudo journalctl -u $NAME"
	exit 1
fi
