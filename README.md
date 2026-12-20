# h-vault-mirror

Run your own mirror of **H-VAULT**, the community archive of HTC's developer site (htcdev.com) and its kernel
source downloads, which HTC is shutting down on 31 December 2026.

H-VAULT was started and is led by XDA user lopccllctk71, to save HTCdev before it goes; see the
[XDA thread](https://xdaforums.com/t/urgent-htcdev-shutdown-help-preserve-htc-developer-resources-before-december-31-2026.4812028/).
This is the mirror software: install it on a Raspberry Pi, a NAS or any Linux box, answer a few questions on a
web page, and it downloads the archive from the other mirrors, checks every file, and keeps itself up to date.

## Install

### Raspberry Pi: no terminal needed

1. Download `h-vault-mirror-pi-<date>.img.xz` from the releases page.
2. Flash it to a microSD card with [Raspberry Pi Imager](https://www.raspberrypi.com/software/) ("Choose OS" →
   "Use custom"). If the Pi will use Wi-Fi, set your Wi-Fi in Imager's settings when it asks.
3. Put the card in the Pi, plug in a USB drive for the files, and switch it on.
4. On a phone or computer on the same network, open **http://h-vault-mirror.local:8450/**. It shows "Setting up your
   mirror" for a few minutes (up to half an hour on a Pi Zero), then the setup page.

It works on every Pi from the Zero W to the Pi 5.

### From your Windows, Mac or Linux computer: the installer app

The **h-vault mirror installer** finds the computers on your network that accept SSH (a Raspberry Pi, a home server,
an old laptop), and installs the mirror on the one you pick: type its username and password, check its fingerprint,
press Install. It carries everything it needs, so the computer you install on only needs Linux, systemd and SSH.
Source in `installer/` (Tauri); it also has a command line: `hvm-installer --scan`, `hvm-installer --install HOST USER`.

### Pi Zero: set up over USB (experimental)

A Pi Zero has no network socket. With the Pi image on its SD card, plug its **USB** port (not PWR) into your computer
and open `tools/usb-setup/index.html` in Chrome or Edge: it shows the install's progress and sets up Wi-Fi, no
screen or keyboard needed. Not yet tried on a real Zero: reports welcome.

### Any Linux computer

On a Raspberry Pi or any Linux computer with systemd:

```sh
curl -fsSL https://raw.githubusercontent.com/NotHMRC/h-vault-mirror/main/install.sh | sh
```

It installs [Podman](https://podman.io) if you don't have it (it asks first), and prints an address like
`http://192.168.1.20:8450/` with a QR code (if port 8450 is taken it uses the first free one up to 8499, and says so).
Open it from a phone or computer on the same network to finish. You pick which drive keeps the files there; it
offers every normal disk partition of 20 GB or more with at least 1 GB free. The mirror only ever gets access to its own
`h-vault-mirror` folder on the drive you pick; a small host helper (installed in `/usr/local/lib/h-vault-mirror`, run by
systemd) lists the drives and does the move. Changing drive restarts the mirror for a few seconds. If your setup page
is opened from a network that isn't a private one, `HVM_LAN=192.0.2.0/24` (comma-separated) at install time always
trusts those networks.

**Updates.** The installer asks whether to install new versions automatically (recommended, and the default). It looks for
a new release every hour, and if the new version doesn't start properly it puts the old one back. To update by hand, run
the same command again. Your downloads are kept either way.

To turn automatic updates off or on later, run the installer again with `HVM_AUTO_UPDATE=0` or `HVM_AUTO_UPDATE=1`:

```sh
curl -fsSL https://raw.githubusercontent.com/NotHMRC/h-vault-mirror/main/install.sh | HVM_AUTO_UPDATE=0 sh
```

To look for one now: `sudo systemctl start h-vault-mirror-update`. What it did: `journalctl -u h-vault-mirror-update`.

### Home servers and NAS boxes

- **CasaOS, Umbrel, Runtipi, Unraid:** listings are in [`stores/`](stores/) (see its README).
- **Anything with Docker (Synology, TrueNAS...):** create a Docker Compose project from [`compose.yml`](compose.yml),
  start it, then open `http://<your NAS>:8450/` from a computer on the same network.

## Setting it up

The setup page only opens from your local network. It starts with the recommended settings and one **Start**
button: Auto, half the free space of the roomiest drive, public with a free address. **Customise** lets you change any of it:

1. **What to keep, and where.** Pick the drive for the files too (the quick start uses the one with most free space);
   changing it later moves the files across with the sync paused.
   - **Auto** (recommended): you pick a size, and it keeps the files that help the network most: first the ones no
     mirror on your continent has, then the ones nobody in your country has, then the ones with the fewest copies.
     It looks again every 6 hours and swaps files as other mirrors fill the gaps, so old phones end up as easy to
     get as popular ones.
   - Everything (about 500 GB), the most popular phones first up to a size you pick, or just the website (about 1 GB).

   **Fast mode copies** (off by default): also keep a recompressed `.tar.zst` copy of each source file, about a fifth
   smaller, which visitors can pick with the page's Fast switch. They can count in the size you picked (about half as
   many phones) or go on top of it (about four fifths more space). If this box has enough memory and is quicker at
   compressing than at downloading, it makes the copies itself from the files it already has, and keeps one only if
   it matches the network's signed SHA-256 byte for byte; otherwise it downloads them.
2. **Whether to make it public.** If yes, pick how visitors reach it:
   - **A free address** (easiest): `hvm-<name>.toaster.quest`, through a Cloudflare Tunnel the network sets up for
     you. No domain, no ports, no router changes.
   - Your own domain pointing at this box, with ports 80 and 443 forwarded to it; HTTPS is set up automatically.
   - Your own reverse proxy, or your own Cloudflare Tunnel.

   When the first download finishes, a request to join goes to the network owner, and once accepted your mirror
   shows up in every mirror's list. You can add your XDA profile so the list says who runs it.
3. **The page at the top.** The network's own page (kept up to date for you), or your own, written in a visual
   editor, HTML or Markdown.
4. **Where to download from.** A mirror you pick, or automatic: it runs a speed test and uses the fastest.
   Until HTC closes its site (31 December 2026), kernel sources come straight from HTC's own server, and the mirrors
   are only used for what HTC doesn't send.

You can change your answers later from the same page. There are no settings files to edit.

## How it stays in sync

Every 30 minutes it fetches the network's settings: the list of mirrors, the front page and the order to download
in. These are signed by the network owner, and the mirror only accepts a copy with a valid signature that is newer
than the one it has, so nobody can slip in a different list, even another mirror. The list of files (with their
SHA-256) comes the same way, and every downloaded file is checked against it before it's served.

## Uninstall

```sh
curl -fsSL https://raw.githubusercontent.com/NotHMRC/h-vault-mirror/main/uninstall.sh | sh
```

It removes the service, the container and the program, and asks before deleting the downloaded files.

## Ports

| Port | What |
| --- | --- |
| 8450 | The mirror and the setup page, for your local network. The installer lets you pick another |
| 80, 443 | Only for a public mirror that answers visitors itself: the mirror on your domain, over HTTPS |
| 8460 | Only for a public mirror behind your own reverse proxy: point your domain at it. Pick any port on the setup page |
| 8451, 8459 | Used inside, on 127.0.0.1 only |

## For the network owner

`master/h-vault-sign-network` signs the network's settings on the hub. `--init` makes the signing key (keep it on
the hub only) and prints the public key that goes in `NETWORK_KEYS` in `app/hvm.py`. `--init-backup FILE` makes a
second key to keep offline, which mirrors also trust.

`master/h-vault-join` answers join requests: it checks the new mirror, posts Accept/Deny buttons to a Discord
channel, and adds accepted mirrors to the list. A second copy can run as a backup on another mirror.

## Status

Beta (0.1). Running on the network's own servers. Not yet tried by anyone else:

- the Raspberry Pi SD image has not been booted on a real Pi yet;
- USB setup for a Pi Zero is untested;
- making fast-mode copies locally (instead of downloading them) is new.

Problems and reports are very welcome.

## Licence

[MIT](LICENCE.md), by NotHMRC. The setup page's visual editor is [Tiptap](https://tiptap.dev) and
[ProseMirror](https://prosemirror.net), both MIT. Icons are from [Lucide](https://lucide.dev) (ISC).
