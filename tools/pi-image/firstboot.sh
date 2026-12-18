#!/bin/sh
# First boot of the h-vault-mirror Pi image: install podman, get the container, start the mirror. While that runs,
# http://h-vault-mirror.local:8450/ shows a page saying so. Runs once; the service turns itself off when it's done.
set -eu
SRC=/usr/local/share/h-vault-mirror
LOG=/var/log/h-vault-mirror-firstboot.log
exec >>"$LOG" 2>&1
echo "== $(date) first boot"

python3 -m http.server 8450 --bind 0.0.0.0 --directory "$SRC/tools/pi-image/installing" >/dev/null 2>&1 &
page=$!
trap 'kill $page 2>/dev/null || true' EXIT

# Wait for the network (Wi-Fi set in Raspberry Pi Imager can take a minute)
for _ in $(seq 60); do
	getent hosts deb.debian.org >/dev/null 2>&1 && break
	sleep 5
done
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y podman avahi-daemon
systemctl enable --now avahi-daemon
# Get the container now, while the page is still up (installing it below then takes seconds)
podman pull -q ghcr.io/nothmrc/h-vault-mirror:latest || podman build -q -t localhost/h-vault-mirror "$SRC"

kill $page 2>/dev/null || true
wait $page 2>/dev/null || true
if podman image exists ghcr.io/nothmrc/h-vault-mirror:latest; then build=; else build=1; fi
HVM_YES=1 HVM_SOURCE="$SRC" HVM_BUILD="$build" sh "$SRC/install.sh"
systemctl disable h-vault-mirror-firstboot.service
echo "== $(date) done"
