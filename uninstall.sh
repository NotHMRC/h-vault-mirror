#!/bin/sh
# Removes h-vault-mirror: the service, the container, its image and the program. Asks before deleting the downloads.
#   curl -fsSL https://raw.githubusercontent.com/NotHMRC/h-vault-mirror/main/uninstall.sh | sh
# Podman itself stays installed.
set -eu

APP_DIR=/opt/h-vault-mirror
NAME=h-vault-mirror
IMAGE=localhost/h-vault-mirror
PORT=8450

say() { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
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
if [ "$(id -u)" -eq 0 ]; then SUDO=""; else SUDO="sudo"; fi

[ -f "$APP_DIR/install.env" ] || { echo "h-vault-mirror doesn't seem to be installed (no $APP_DIR/install.env)."; exit 0; }
. "$APP_DIR/install.env"

ask "Remove h-vault-mirror from this computer? [y/N]" n
case "$reply" in [Yy]*) ;; *) echo "Nothing removed."; exit 0 ;; esac

$SUDO systemctl disable --now "$NAME" >/dev/null 2>&1 || true
$SUDO systemctl disable --now "$NAME-update.timer" "$NAME-drives.timer" "$NAME-apply.path" >/dev/null 2>&1 || true
$SUDO rm -f "/etc/systemd/system/$NAME.service" "/etc/systemd/system/$NAME-drives.service" "/etc/systemd/system/$NAME-drives.timer" \
	"/etc/systemd/system/$NAME-apply.service" "/etc/systemd/system/$NAME-apply.path" \
	"/etc/systemd/system/$NAME-update.service" "/etc/systemd/system/$NAME-update.timer"
$SUDO rm -rf /usr/local/lib/h-vault-mirror
$SUDO systemctl daemon-reload
$SUDO podman rm -f "$NAME" >/dev/null 2>&1 || true
$SUDO podman rmi -f "$IMAGE" >/dev/null 2>&1 || true
say "Stopped and removed the service and container"

if [ "${HVM_NO_FIREWALL:-}" = 1 ]; then :
elif command -v firewall-cmd >/dev/null && $SUDO firewall-cmd --state >/dev/null 2>&1; then
	$SUDO firewall-cmd -q --permanent --remove-port=$PORT/tcp || true
	ask "Also close ports 80 and 443 in the firewall? Say no if something else here uses them. [y/N]" n
	case "$reply" in [Yy]*) for p in 80 443; do $SUDO firewall-cmd -q --permanent --remove-port=$p/tcp || true; done ;; esac
	$SUDO firewall-cmd -q --reload
elif command -v ufw >/dev/null && $SUDO ufw status 2>/dev/null | grep -q active; then
	$SUDO ufw delete allow $PORT/tcp >/dev/null || true
	ask "Also close ports 80 and 443 in the firewall? Say no if something else here uses them. [y/N]" n
	case "$reply" in [Yy]*) for p in 80 443; do $SUDO ufw delete allow $p/tcp >/dev/null || true; done ;; esac
fi

size=$($SUDO du -sh "$DATA_DIR" 2>/dev/null | cut -f1)
ask "Delete the downloaded files too ($size in $DATA_DIR)? This can't be undone. [y/N]" n
case "$reply" in
	[Yy]*) $SUDO rm -rf "$DATA_DIR"; say "Deleted $DATA_DIR" ;;
	*) say "Kept $DATA_DIR. Reinstalling later picks up where it left off." ;;
esac
$SUDO rm -rf "$APP_DIR"
say "h-vault-mirror is removed."
