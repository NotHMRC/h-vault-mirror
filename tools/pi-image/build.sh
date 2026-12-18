#!/bin/sh
# Builds h-vault-mirror-pi.img.xz: Raspberry Pi OS Lite (32-bit, so it runs on every Pi from the Zero W to the Pi 5)
# with the mirror installing itself on first boot. Run as root on any Linux box with losetup and xz:
#   sudo sh tools/pi-image/build.sh [output-dir]
# Flash the result with Raspberry Pi Imager ("Use custom"); set Wi-Fi there if the Pi has no cable.
set -eu
here=$(cd "$(dirname "$0")/../.." && pwd)
out=${1:-$PWD}
work=$(mktemp -d)
mnt=$work/root
cleanup() {
	umount "$mnt" 2>/dev/null || true
	[ -n "${loop:-}" ] && losetup -d "$loop" 2>/dev/null || true
	rm -rf "$work"
}
trap cleanup EXIT

base=https://downloads.raspberrypi.com/raspios_lite_armhf_latest
echo "== downloading Raspberry Pi OS Lite (about 450 MB)"
url=$(curl -fsSLI -o /dev/null -w '%{url_effective}' "$base")
curl -fsSL "$url" -o "$work/os.img.xz"
curl -fsSL "$url.sha256" -o "$work/os.sha256"
want=$(cut -d' ' -f1 "$work/os.sha256")
have=$(sha256sum "$work/os.img.xz" | cut -d' ' -f1)
[ "$want" = "$have" ] || { echo "checksum mismatch for $url"; exit 1; }
echo "== $(basename "$url") checks out"
xz -d -T0 "$work/os.img.xz"

loop=$(losetup -Pf --show "$work/os.img")
mkdir -p "$mnt"
mount "${loop}p2" "$mnt"

echo "== adding the mirror"
dest=$mnt/usr/local/share/h-vault-mirror
mkdir -p "$dest"
tar -C "$here" --exclude=.git --exclude=node_modules --exclude=target --exclude=./installer --exclude='*.img*' -cf - . | tar -C "$dest" -xf -
install -m 644 "$here/tools/pi-image/h-vault-mirror-firstboot.service" "$mnt/etc/systemd/system/"
ln -sf /etc/systemd/system/h-vault-mirror-firstboot.service \
	"$mnt/etc/systemd/system/multi-user.target.wants/h-vault-mirror-firstboot.service"
# USB setup on a Pi Zero (the serial agent does nothing on other models): see tools/usb-setup/
install -m 644 "$here/tools/pi-image/h-vault-mirror-serial.service" "$mnt/etc/systemd/system/"
ln -sf /etc/systemd/system/h-vault-mirror-serial.service \
	"$mnt/etc/systemd/system/multi-user.target.wants/h-vault-mirror-serial.service"
# Its name on the network, unless it's changed in Raspberry Pi Imager: http://h-vault-mirror.local:8450/
echo h-vault-mirror > "$mnt/etc/hostname"
sed -i 's/\braspberrypi\b/h-vault-mirror/g' "$mnt/etc/hosts"

umount "$mnt"
# The Zero's USB port as a device (so the computer it's plugged into sees a serial port); other models are unaffected
mount "${loop}p1" "$mnt"
printf '\n[pi0]\ndtoverlay=dwc2\n[all]\n' >> "$mnt/config.txt"
umount "$mnt"
losetup -d "$loop"
loop=
name=h-vault-mirror-pi-$(date +%Y-%m-%d).img
mv "$work/os.img" "$work/$name"
echo "== compressing"
xz -T0 -6 "$work/$name"
mv "$work/$name.xz" "$out/"
( cd "$out" && sha256sum "$name.xz" > "$name.xz.sha256" )
echo "== $out/$name.xz"
