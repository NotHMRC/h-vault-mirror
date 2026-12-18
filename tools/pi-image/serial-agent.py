#!/usr/bin/python3 -I
"""USB setup for a Pi Zero running the h-vault-mirror image. Plugged into a computer's USB port (the Zero's "USB"
port, not "PWR"), the Zero shows up as a serial port, and the USB setup page (Chrome or Edge, Web Serial) talks to
this: it shows how the install is going and sets up Wi-Fi, since a Zero has no network socket.

One JSON object per line each way. Requests: {"cmd": "status" | "log" | "networks"}, {"cmd": "wifi", "ssid": ...,
"psk": ..., "country": "GB"}. Only someone with the Pi in their hands can use this, so it asks for no password.
On any Pi other than a Zero it does nothing."""
import json, os, subprocess, sys, termios, time, tty

TTY = '/dev/ttyGS0'
LOG = '/var/log/h-vault-mirror-firstboot.log'


def sh(*cmd, timeout=60):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


def status():
    _, ips = sh('hostname', '-I')
    code, out = sh('nmcli', '-t', '-f', 'ACTIVE,SSID', 'dev', 'wifi')
    ssid = next((l[4:].replace('\\:', ':') for l in out.splitlines() if l.startswith('yes:')), '') if code == 0 else ''
    _, first = sh('systemctl', 'is-active', 'h-vault-mirror-firstboot.service')
    _, mirror = sh('systemctl', 'is-active', 'h-vault-mirror.service')
    ip = (ips.split() or [''])[0]
    return {'hostname': os.uname().nodename, 'ips': ips.split(), 'wifi': ssid,
            'installing': first == 'active' or first == 'activating', 'running': mirror == 'active',
            'setup_url': f'http://{ip}:8450/' if ip else ''}


def log():
    try:
        with open(LOG, errors='replace') as f:
            return {'lines': f.read().splitlines()[-40:]}
    except OSError:
        return {'lines': []}


def networks():
    sh('nmcli', 'dev', 'wifi', 'rescan', timeout=20)
    _, out = sh('nmcli', '-t', '-f', 'SSID,SIGNAL,SECURITY', 'dev', 'wifi', 'list', timeout=20)
    seen, nets = set(), []
    for line in out.splitlines():
        parts = line.replace('\\:', '\0').split(':')
        if len(parts) >= 3 and parts[0] and parts[0] not in seen:
            seen.add(parts[0])
            nets.append({'ssid': parts[0].replace('\0', ':'), 'signal': int(parts[1] or 0), 'secure': bool(parts[2])})
    return {'networks': sorted(nets, key=lambda n: -n['signal'])}


def wifi(req):
    ssid, psk, country = str(req.get('ssid', '')), str(req.get('psk', '')), str(req.get('country', 'GB')).upper()[:2]
    if not ssid:
        return {'error': 'no network name'}
    # A leading '-' would be read as an nmcli option, and control characters have no place in a name
    if ssid.startswith('-') or len(ssid.encode()) > 32 or any(ord(c) < 32 or ord(c) == 127 for c in ssid):
        return {'error': 'that network name is not valid'}
    if psk and not 8 <= len(psk) <= 63:
        return {'error': 'the password must be 8 to 63 characters'}
    if country.isalpha():
        sh('raspi-config', 'nonint', 'do_wifi_country', country)
    sh('rfkill', 'unblock', 'wifi')
    args = ['nmcli', 'dev', 'wifi', 'connect', ssid] + (['password', psk] if psk else [])
    code, out = sh(*args, timeout=90)
    if code:
        return {'error': out.splitlines()[-1] if out else 'could not connect'}
    # If the first-boot install gave up waiting for a network, start it again now there is one
    _, enabled = sh('systemctl', 'is-enabled', 'h-vault-mirror-firstboot.service')
    _, active = sh('systemctl', 'is-active', 'h-vault-mirror-firstboot.service')
    if enabled == 'enabled' and active not in ('active', 'activating'):
        sh('systemctl', 'start', '--no-block', 'h-vault-mirror-firstboot.service')
    return {'ok': True}


def handle(req):
    cmd = req.get('cmd')
    if cmd == 'status':
        return status()
    if cmd == 'log':
        return log()
    if cmd == 'networks':
        return networks()
    if cmd == 'wifi':
        return wifi(req)
    return {'error': 'unknown command'}


def serve():
    fd = os.open(TTY, os.O_RDWR | os.O_NOCTTY)
    tty.setraw(fd)
    attrs = termios.tcgetattr(fd)
    attrs[3] &= ~termios.ECHO
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    buf = b''
    while True:
        chunk = os.read(fd, 4096)
        if not chunk:
            time.sleep(0.2)
            continue
        buf += chunk
        while b'\n' in buf:
            line, buf = buf.split(b'\n', 1)
            line = line.strip()
            if not line:
                continue
            req = {}
            try:
                req = json.loads(line)
                reply = handle(req)
            except Exception as e:      # a garbled line shouldn't stop it
                reply = {'error': str(e)[:200]}
            reply['id'] = req.get('id') if isinstance(req, dict) else None
            os.write(fd, (json.dumps(reply) + '\n').encode())


def main():
    try:
        with open('/proc/device-tree/model') as f:
            if 'Zero' not in f.read():
                return
    except OSError:
        return
    subprocess.run(['modprobe', 'g_serial'], check=False)
    for _ in range(30):
        if os.path.exists(TTY):
            break
        time.sleep(1)
    while True:
        try:
            serve()
        except OSError:
            time.sleep(2)       # unplugged and plugged back in: open it again


if __name__ == '__main__':
    sys.exit(main())
