"""Fetch Cloudflare's cloudflared for this CPU, check it against the checksum Cloudflare published, install it.
Used by the Containerfile (Cloudflare's own image only exists for amd64 and arm64; this covers 32-bit Pis too).
Update VERSION and SUMS together, from https://github.com/cloudflare/cloudflared/releases."""
import hashlib, os, platform, sys, urllib.request

VERSION = '2026.12.1'
SUMS = {
    'amd64': '0b11d07d65a43a66da5f9a883a8defe8aa5da0d69b4cfcf461601cd32cbf7657',
    'arm64': 'b577984c074b37547753266775915340caf31b43893d26f62093bec172b89ae9',
    'armhf': 'c9d42486f30350fe2ab6317438315f5316478c97e6369d9bae80bfa23f7c1c42',   # ARMv7: Pi 2, 3, Zero 2 W on 32-bit
    'arm': '9abbc69b4a2474653c057f92f03ab2cb02e026ceb85231cba2461877290225e1',     # ARMv6: Pi 1, Zero, Zero W
}

arch, variant = (sys.argv[1:] + ['', ''])[:2]
if not arch:                                   # plain "docker build" without BuildKit doesn't pass TARGETARCH
    arch, variant = {'x86_64': ('amd64', ''), 'aarch64': ('arm64', ''), 'armv7l': ('arm', 'v7'),
                     'armv6l': ('arm', 'v6')}.get(platform.machine(), (platform.machine(), ''))
name = {'amd64': 'amd64', 'arm64': 'arm64'}.get(arch) or ('armhf' if arch == 'arm' and variant == 'v7' else
                                                         'arm' if arch == 'arm' else None)
if not name:
    sys.exit(f'No cloudflared for {arch}/{variant}: free addresses and Cloudflare Tunnels will not work here.')
url = f'https://github.com/cloudflare/cloudflared/releases/download/{VERSION}/cloudflared-linux-{name}'
with urllib.request.urlopen(url, timeout=300) as r:
    data = r.read()
if hashlib.sha256(data).hexdigest() != SUMS[name]:
    sys.exit(f'cloudflared-linux-{name} does not match its published checksum; not installing it.')
with open('/usr/local/bin/cloudflared', 'wb') as f:
    f.write(data)
os.chmod('/usr/local/bin/cloudflared', 0o755)
print(f'cloudflared {VERSION} ({name}) installed')
