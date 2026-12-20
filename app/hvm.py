#!/usr/bin/env python3
"""h-vault-mirror: a self-hosted mirror of the H-VAULT HTCdev archive.

One process runs everything:
  - network: every 30 minutes, fetch the network's signed settings (mirror list, intro, logo, download order) and
    accept them only if the Ed25519 signature matches one of NETWORK_KEYS. Local copies are overwritten every time.
  - sync: download the files picked on the setup page from the other mirrors, check every SHA-256, keep in sync.
  - index: build the folder listings, SHA256SUMS and /_hidden/*.json with h-vault-index (the same generator the
    network's own mirrors run, so this mirror can join the merged site).
  - caddy: serve it all. Port 8450 is for the local network (and the setup page); a public domain, if chosen, gets
    HTTPS automatically.
  - setup: the first-time setup page at http://<this box>:8450/, which only answers the local network.

There are no settings files to edit: everything comes from the setup page and the signed network settings.
"""
import base64, hashlib, hmac, html, math, http.server, ipaddress, json, os, re, secrets, shutil, signal, subprocess, sys, threading, time
import socket, urllib.error, urllib.parse, urllib.request

VERSION = '0.1.0'
# The network owner's public keys: the hub's, and a backup kept offline in case the hub is lost. Only settings signed
# with one of the matching private keys are accepted.
NETWORK_KEYS = ['VyFk/mKzevfYawiM1mVtbzMEa8u7B0Sv720QOY4cutQ=', 'sRNkJN9Hsxubh5Ry2/mF906Vyxi5WiC0/KxUXqA/1YE=']
# Where to look first for the signed settings and file list. After that, every mirror in the list: each one passes
# both on (/_hidden/network.json and /_hidden/network-files.json), and the signature makes it safe to take them from
# anyone. The last one is on Cloudflare, so a new install can start even with both hubs down.
HUB_SOURCES = ['https://h-vault-slow.toaster.quest', 'https://h-vault-fast.toaster.quest', 'https://h-vault.toaster.quest',
               'https://h-vault-speedofcloudflare.toaster.quest']
JOIN_URL = 'https://h-vault.toaster.quest/_join'
# Free addresses the network hands out to mirrors without a domain: hvm-<name>.<FREE_DOMAIN>, through a Cloudflare Tunnel
FREE_DOMAIN = 'toaster.quest'
FREE_NAME = re.compile(r'^[a-z0-9](?:[a-z0-9-]{1,28}[a-z0-9])$')

DATA = os.environ.get('HVM_DATA', '/data')
FILES, LISTINGS, STATIC, HOME = (os.path.join(DATA, d) for d in ('files', 'listings', 'static', 'home'))
# Where the files and fast copies live: DATA by default, or <drive picked on the setup page>/h-vault-mirror. Listings,
# state and the rest always stay in DATA. apply_store() sets these from the saved setup.
FAST = os.path.join(DATA, 'fast')
INCOMING = os.path.join(DATA, 'incoming')
STORE_MOUNT = '/store'      # the chosen drive's h-vault-mirror folder, when the host helper mounted one (see host/host.sh)
STORE_TARGET = os.environ.get('HVM_STORE_TARGET', '') if os.path.isdir(STORE_MOUNT) else ''   # that drive's mount point on the host
STATE_FILE = os.path.join(DATA, 'state.json')
NETWORK_FILE = os.path.join(DATA, 'network.json')
CONFIG = os.path.join(HOME, '.config', 'h-vault')
APP = os.path.dirname(os.path.abspath(__file__))
CADDYFILE = os.path.join(DATA, 'Caddyfile')
LAN_PORT = int(os.environ.get('HVM_LAN_PORT', '8450'))
# Set by app-store installs (Umbrel, CasaOS) whose dashboard opens the setup page through its own local proxy
LAN_PROXY = os.environ.get('HVM_LAN_PROXY') == '1'
# On a server with no firewall in front (a VPS), HVM_BIND=127.0.0.1 keeps the setup page and the reverse-proxy port
# off the internet: reach them through an SSH tunnel and the server's own web server instead
BIND = os.environ.get('HVM_BIND', '')
API_PORT = 8451
# Caddy adds this to every request it passes to the setup API, so other programs (or users) on the same box can't talk
# to 127.0.0.1:API_PORT directly and claim to be on the local network. New each start; Caddy gets it in its environment.
API_KEY = secrets.token_urlsafe(32)
ZSTD = ''                # the zstd version in this image, filled in at start-up
RUN_DIR = os.path.join(DATA, 'run')                       # 0700: Caddy's admin API is a socket in here, not a TCP port
ADMIN_SOCKET = os.path.join(RUN_DIR, 'caddy-admin.sock')   # (any local user can reach a TCP port; only we can reach this)
TUNNEL_PORT = 8459                 # 127.0.0.1 only: where a Cloudflare Tunnel hands visitors over
TUNNEL_TOKEN = os.path.join(DATA, 'tunnel-token')
UA = f'h-vault-mirror/{VERSION} (+https://github.com/NotHMRC/h-vault-mirror)'
NETWORK_EVERY = 30 * 60
RESYNC_EVERY = 6 * 3600
MIRROR_LIST_MAX = 8 * 1024 ** 2      # other mirrors' files.json: they are unsigned, so never trust their size
SLOWEST_BPS = 10_000               # a download under this, averaged over STALL_WINDOW, is dropped for the next source
STALL_WINDOW = 120
KEEP_FREE = 2 * 1024 ** 3          # never fill the disk past this

lock = threading.RLock()
file_lock = threading.Lock()       # held for each file the sync handles, and for a whole move of the files
moving = threading.Event()
wake = threading.Event()           # set to make the sync loop look again now
reindex_wanted = threading.Event()
index_lock = threading.Lock()       # one page build at a time (the sync and the index loop can both ask for one)
progress = {'phase': 'starting'}


def log(*a):
    print(time.strftime('%Y-%m-%d %H:%M:%S'), *a, flush=True)


# ---------- state (only ever written by this program) ----------

def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {'setup': {'done': False}, 'join': {'status': 'none'}}


def save_state(st):
    tmp = STATE_FILE + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, STATE_FILE)


def update_state(fn):
    with lock:
        st = load_state()
        fn(st)
        save_state(st)
        return st


# ---------- where the files are kept ----------

def store_dir():
    """Where files, fast and incoming live: /store when the host helper mounted a drive's folder, else DATA. It can only
    change by the container being recreated, so it is fixed for the life of the process."""
    return STORE_MOUNT if STORE_TARGET else DATA


def apply_store():
    """Point FILES, FAST and INCOMING at store_dir()."""
    global FILES, FAST, INCOMING
    root = store_dir()
    FILES, FAST, INCOMING = (os.path.join(root, d) for d in ('files', 'fast', 'incoming'))
    for d in (FILES, FAST, INCOMING):
        os.makedirs(d, exist_ok=True)


# A drive is offered only if it has room for a useful share of the archive and some space left. The host helper
# (host/host.sh) applies the same rule when it lists them.
MIN_TOTAL = 20e9
MIN_FREE = 1e9
DRIVES_FILE = os.path.join(DATA, 'run', 'drives.json')
REQUEST_FILE = os.path.join(DATA, 'run', 'storage-request')
RESULT_FILE = os.path.join(DATA, 'run', 'storage-result.json')
MOVE_PROGRESS_FILE = os.path.join(DATA, 'run', 'move-progress.json')


def _space(path):
    u = os.statvfs(path)
    return u.f_bavail * u.f_frsize, u.f_blocks * u.f_frsize


def read_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def listed_drives():
    """What the host helper last wrote to drives.json (it refreshes it every minute, so a drive just plugged in shows up
    within one); empty if it hasn't yet, or isn't installed."""
    if not os.path.exists(DRIVES_FILE):
        # No host helper (compose.yml installs on a NAS): the only place is the main drive, as this app sees it
        try:
            free, total = _space(DATA)
        except OSError:
            return []
        return [{'path': DATA, 'label': 'main', 'main': True, 'free_gb': round(free / 1e9, 1), 'total_gb': round(total / 1e9, 1)}]
    raw = read_json(DRIVES_FILE, [])
    out = []
    for d in raw if isinstance(raw, list) else []:
        try:
            out.append({'path': str(d['path']), 'label': str(d.get('label') or d['path']), 'main': bool(d.get('main')),
                        'free_gb': float(d['free_gb']), 'total_gb': float(d['total_gb'])})
        except (KeyError, TypeError, ValueError):
            continue
    return out


def drives():
    """Places the files can go, for the setup page: the main drive (if big enough) and the other drives the host helper
    found. The saved choice is always listed so the page doesn't lose it, marked full if it no longer qualifies (such an
    entry can be kept, never newly picked)."""
    current = STORE_TARGET
    out = []
    for d in listed_drives():
        out.append({'path': d['path'], 'label': "This computer's main drive" if d['main'] else d['label'],
                    'default': d['main'], 'free_gb': d['free_gb'], 'total_gb': d['total_gb'],
                    'current': (not current) if d['main'] else d['path'] == current,
                    'full': d['total_gb'] * 1e9 < MIN_TOTAL or d['free_gb'] * 1e9 < MIN_FREE})
    if not any(d['current'] for d in out):
        try:
            free, total = _space(store_dir())
        except OSError:
            free = total = 0
        out.insert(0, {'path': current or DATA, 'label': current or "This computer's main drive", 'default': not current,
                       'free_gb': round(free / 1e9, 1), 'total_gb': round(total / 1e9, 1), 'current': True, 'full': True})
    return out


def check_storage(storage):
    """'' (the main drive) or the mount point of one of the listed drives; returns what to save. The saved choice may be
    kept even if its drive has since filled up."""
    listed = drives()
    if not isinstance(storage, str):
        raise ValueError('Pick one of the drives in the list.')
    for d in listed:
        if d['default'] == (not storage) and (not storage or d['path'] == storage):
            if d['full'] and not d['current']:
                raise ValueError('That drive is too small or full. Pick another.' if storage else
                                 'The main drive is too small or full. Pick another.')
            return storage
    raise ValueError('Pick one of the drives in the list.')


# ---------- HTTP helpers ----------

def public_ip(ip):
    """A global address, looking through the IPv4 hidden inside IPv6 forms (::ffff:10.0.0.1, 6to4, Teredo)."""
    a = ipaddress.ip_address(ip.split('%')[0])
    if a.version == 6:
        inner = a.ipv4_mapped or (a.sixtofour if a.sixtofour else None) or (a.teredo[1] if a.teredo else None)
        if inner:
            return public_ip(str(inner))
    return a.is_global


def public_url(url):
    """http(s) only, and the host must resolve to global addresses only (a redirect must not reach the LAN or loopback)."""
    u = urllib.parse.urlsplit(url)
    if u.scheme not in ('http', 'https') or not u.hostname:
        return False
    try:
        addrs = {a[4][0] for a in socket.getaddrinfo(u.hostname, u.port or (443 if u.scheme == 'https' else 80),
                                                     proto=socket.IPPROTO_TCP)}
        return bool(addrs) and all(public_ip(a) for a in addrs)
    except (socket.gaierror, ValueError):
        return False


class _SafeRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not public_url(urllib.parse.urljoin(req.full_url, newurl)):
            return None             # becomes an HTTPError: a mirror may not bounce us to somewhere private
        return super().redirect_request(req, fp, code, msg, headers, newurl)


OPENER = urllib.request.build_opener(_SafeRedirects)


def fetch(url, timeout=30, limit=64 * 1024 ** 2):
    """The body, at most limit bytes, within timeout*4 seconds in total (the socket timeout alone lets a trickle run on)."""
    req = urllib.request.Request(url, headers={'User-Agent': UA})
    end = time.monotonic() + timeout * 4
    out, got = [], 0
    with OPENER.open(req, timeout=timeout) as r:
        while got < limit:
            if time.monotonic() > end:
                raise TimeoutError(f'too slow: {url}')
            block = r.read(min(65536, limit - got))
            if not block:
                break
            out.append(block)
            got += len(block)
    return b''.join(out)


def post_json(url, body, timeout=60):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method='POST',
                                 headers={'User-Agent': UA, 'Content-Type': 'application/json'})
    try:
        with OPENER.open(req, timeout=timeout) as r:
            return json.loads(r.read() or b'{}')
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read() or b'{}') | {'http_status': e.code}
        except ValueError:
            return {'http_status': e.code, 'error': f'HTTP {e.code}'}


# ---------- signed network settings ----------

# Ed25519 signature check (RFC 8032, section 5.1.7), in plain Python so the kit installs on anything without
# compiling a crypto library (a Pi Zero takes hours to build one). Only checks signatures; it never holds a key.
_P = 2 ** 255 - 19
_L = 2 ** 252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)


def _add(a, b):
    x1, y1, z1, t1 = a
    x2, y2, z2, t2 = b
    a_, b_ = (y1 - x1) * (y2 - x2) % _P, (y1 + x1) * (y2 + x2) % _P
    c_, d_ = 2 * t1 * t2 * _D % _P, 2 * z1 * z2 % _P
    e, f, g, h = b_ - a_, d_ - c_, d_ + c_, b_ + a_
    return e * f % _P, g * h % _P, f * g % _P, e * h % _P


def _mul(s, p):
    q = (0, 1, 1, 0)
    while s:
        if s & 1:
            q = _add(q, p)
        p = _add(p, p)
        s >>= 1
    return q


def _same(a, b):
    return (a[0] * b[2] - b[0] * a[2]) % _P == 0 and (a[1] * b[2] - b[1] * a[2]) % _P == 0


def _point(s):
    if len(s) != 32:
        return None
    y = int.from_bytes(s, 'little')
    sign, y = y >> 255, y & ((1 << 255) - 1)
    if y >= _P:
        return None
    x2 = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    if x2 == 0:
        return None if sign else (0, y, 1, 0)
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P:
        x = x * _SQRT_M1 % _P
    if (x * x - x2) % _P:
        return None
    if x & 1 != sign:
        x = _P - x
    return x, y, 1, x * y % _P


_B = _point((4 * pow(5, _P - 2, _P) % _P).to_bytes(32, 'little'))


def ed25519_ok(public_key, message, signature):
    """True if signature (64 bytes) is public_key's (32 bytes) signature of message."""
    if len(public_key) != 32 or len(signature) != 64:
        return False
    a, r = _point(public_key), _point(signature[:32])
    s = int.from_bytes(signature[32:], 'little')
    if a is None or r is None or s >= _L:
        return False
    h = int.from_bytes(hashlib.sha512(signature[:32] + public_key + message).digest(), 'little') % _L
    return _same(_mul(s, _B), _add(r, _mul(h, a)))


class InvalidSignature(ValueError):
    pass


def verify(raw):
    """The settings inside a network.json, if the network's key signed them. Raises otherwise."""
    outer = json.loads(raw)
    data = outer['data']
    sig = base64.b64decode(outer['sig'])
    if not any(ed25519_ok(base64.b64decode(k), data.encode(), sig) for k in NETWORK_KEYS):
        raise InvalidSignature("network.json isn't signed by the network's key")
    bundle = json.loads(data)
    if bundle.get('format') != 1:
        raise ValueError('unknown network.json format')
    return bundle


def current_bundle():
    try:
        with open(NETWORK_FILE, 'rb') as f:
            return verify(f.read())
    except (FileNotFoundError, ValueError, KeyError, InvalidSignature):
        return None


def real_mirrors(bundle):
    """Mirrors in the list that serve files at https://host/<path> (not virtual or archive ones)."""
    out = []
    for line in (bundle or {}).get('mirrors.txt', '').splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('['):           # virtual mirrors from here on
            break
        parts = [p.strip() for p in line.split('|')]
        if len(parts) < 2:
            continue
        u = urllib.parse.urlsplit(parts[1])
        if u.scheme == 'https' and u.netloc and u.path in ('', '/'):
            out.append({'label': parts[0], 'origin': f'https://{u.netloc}'})
    return out


TEMPLATE = re.compile(r'\{\{\s*(\w+)\s*\}\}')
INTRO_MODES = ('network', 'visual', 'html', 'markdown')


def human(n):
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1000 or unit == 'TB':
            return f'{n:.0f} {unit}' if unit == 'B' else f'{n:.1f} {unit}'
        n /= 1000


def local_counts():
    files = dl = size = 0
    for root, _, names in os.walk(FILES):
        top = os.path.relpath(root, FILES).split(os.sep)[0]
        for n in names:
            try:
                size += os.stat(os.path.join(root, n)).st_size
            except FileNotFoundError:
                continue
            files += 1
            dl += top == 'dl4.htc.com'
    return files, dl, size


def render_intro(bundle, st, mode=None, src=None):
    """The page at the top of the mirror: the network's intro, or the owner's own with {{templates}} filled in.
    {{logo}} is left for h-vault-index, which swaps in the logo. Filled-in values are never expanded again."""
    setup = st['setup']
    network = (bundle or {}).get('intro.html', '')
    mode = mode or setup.get('intro_mode', 'network')
    if mode == 'network':
        return network
    src = setup.get('intro_src', '') if src is None else src
    if mode == 'markdown':
        import markdown
        src = markdown.markdown(src, extensions=['extra', 'sane_lists'], output_format='html')
    files, dl, size = local_counts()
    j = st.get('join', {})
    values = {'network_intro': network, 'name': html.escape(setup.get('label', '')),
              'operator': html.escape(j.get('xda_name', '')) if j.get('xda_verified') else '',
              'files': f'{files:,}', 'dlfiles': f'{dl:,}', 'size': human(size)}
    return TEMPLATE.sub(lambda m: values.get(m.group(1), m.group(0)), src)


def write_config(bundle):
    """Overwrite the local copies of the network's files. Returns True if anything on disk was different."""
    os.makedirs(CONFIG, exist_ok=True)
    changed = False
    st = load_state()
    for name in ('mirrors.txt', 'intro.html', 'logo.html'):
        path = os.path.join(CONFIG, name)
        new = render_intro(bundle, st) if name == 'intro.html' else bundle.get(name, '')
        try:
            with open(path, encoding='utf-8') as f:
                same = f.read() == new
        except FileNotFoundError:
            same = False
        if not same:
            if os.path.exists(path):
                os.chmod(path, 0o644)
            with open(path + '.tmp', 'w', encoding='utf-8') as f:
                f.write(new)
            os.replace(path + '.tmp', path)
            changed = True
        os.chmod(path, 0o444)
    return changed


def update_network():
    have = current_bundle()
    sources = HUB_SOURCES + [m['origin'] for m in real_mirrors(have) if m['origin'] not in HUB_SOURCES]
    for src in sources:
        try:
            raw = fetch(src + '/_hidden/network.json')
            new = verify(raw)
        except Exception as e:  # unreachable, not signed by the network, or broken: try the next one
            log('network settings from', src, 'not used:', type(e).__name__, str(e)[:120])
            continue
        if have and new['signed_at'] < have['signed_at']:
            continue                       # older than what we have: someone replaying an old list
        if not have or new['signed_at'] > have['signed_at']:
            with open(NETWORK_FILE + '.tmp', 'wb') as f:
                f.write(raw)
            os.replace(NETWORK_FILE + '.tmp', NETWORK_FILE)
            pass_on()
            have = new
            log('network settings updated, signed', time.strftime('%Y-%m-%d %H:%M', time.gmtime(new['signed_at'] / 1000)))
        break
    if have:
        if write_config(have):
            reindex_wanted.set()
        check_join(have)
    return have


def pass_on():
    """Serve the signed settings, and the file list they vouch for once we have it, so other installs can start from us.
    The list goes first, so network.json here never points at a list we don't have."""
    hidden = os.path.join(STATIC, '_hidden')
    bundle = current_bundle()
    try:
        with open(os.path.join(DATA, 'files.json'), 'rb') as f:
            raw = f.read()
        if not bundle or hashlib.sha256(raw).hexdigest() != bundle['files_sha256']:
            return
        with open(os.path.join(hidden, 'network-files.json.tmp'), 'wb') as f:
            f.write(raw)
        os.replace(os.path.join(hidden, 'network-files.json.tmp'), os.path.join(hidden, 'network-files.json'))
        shutil.copyfile(NETWORK_FILE, os.path.join(hidden, 'network.json.tmp'))
        os.replace(os.path.join(hidden, 'network.json.tmp'), os.path.join(hidden, 'network.json'))
    except FileNotFoundError:
        pass


def join_loop():
    """While a join request is open (or a free address is still being set up), ask about it every 2 minutes."""
    while True:
        time.sleep(120)
        try:
            st = load_state()
            j = st.get('join', {})
            free = st['setup'].get('reach') == 'free' and j.get('status') == 'accepted'
            # A free address still being set up, or one Cloudflare stopped recognising (the network owner removed it)
            if j.get('status') == 'pending' or free and (not os.path.exists(TUNNEL_TOKEN)
                                                         or 'recognise' in str(progress.get('tunnel', ''))):
                check_join(current_bundle() or {})
        except Exception as e:
            log('join check failed:', e)


def network_loop():
    while True:
        try:
            update_network()
        except Exception as e:
            log('network update failed:', e)
        time.sleep(NETWORK_EVERY)


# ---------- what to download ----------

def safe_rel(p):
    """A relative path that stays inside its folder: no leading /, no .., no empty or . parts, no backslashes."""
    return (isinstance(p, str) and 0 < len(p) < 1024 and not p.startswith('/') and '\\' not in p and '\0' not in p
            and all(part not in ('', '.', '..') for part in p.split('/')))


def clean_list(files):
    """Only well-formed entries with safe paths, even from a signed list: a hub mistake must not reach outside."""
    return {p: v for p, v in files.items() if safe_rel(p) and isinstance(v, list) and len(v) >= 3} \
        if isinstance(files, dict) else {}


def master_fast(bundle, key='fast'):
    """{original path: [fast name, size, sha256]}: the fast-mode copies in the same signed file list (or, with
    key='fast_info', {original path: [unpacked size, zstd version]} for the ones mirrors can make themselves)."""
    try:
        with open(os.path.join(DATA, 'files.json'), 'rb') as f:
            raw = f.read()
        if hashlib.sha256(raw).hexdigest() == bundle['files_sha256']:
            out = json.loads(raw).get(key) or {}
            if key == 'fast':
                out = {p: e for p, e in clean_list(out).items()
                       if isinstance(e[0], str) and re.fullmatch(r'[^/\\]+\.tar\.zst', e[0]) and safe_rel(e[0])
                       and '/' in p and safe_rel(fast_path(p, e))}
            return out if isinstance(out, dict) else {}
    except (FileNotFoundError, ValueError):
        pass
    return {}


def master_files(bundle):
    """The hub's file list {path: [size, mtime, sha256]}, checked against the hash in the signed settings."""
    cache = os.path.join(DATA, 'files.json')
    try:
        with open(cache, 'rb') as f:
            raw = f.read()
        if hashlib.sha256(raw).hexdigest() == bundle['files_sha256']:
            return clean_list(json.loads(raw)['files'])
    except (FileNotFoundError, ValueError, KeyError):
        pass
    others = [m['origin'] for m in real_mirrors(bundle) if m['origin'] not in HUB_SOURCES]
    for src in HUB_SOURCES + others:
        try:
            raw = fetch(src + '/_hidden/network-files.json', timeout=60)
        except Exception:
            continue
        if hashlib.sha256(raw).hexdigest() == bundle['files_sha256']:
            with open(cache + '.tmp', 'wb') as f:
                f.write(raw)
            os.replace(cache + '.tmp', cache)
            pass_on()
            return clean_list(json.loads(raw)['files'])
    raise RuntimeError("couldn't get a file list matching the signed settings yet (the hub may be mid-rebuild)")


# Country (ISO 3166 alpha-2) -> continent, for "is anyone near me mirroring this?"
_CONTINENTS = {
    'EU': 'AD AL AT AX BA BE BG BY CH CY CZ DE DK EE ES FI FO FR GB GG GI GR HR HU IE IM IS IT JE LI LT LU LV MC MD ME MK '
          'MT NL NO PL PT RO RS RU SE SI SJ SK SM UA VA XK',
    'AS': 'AE AF AM AZ BD BH BN BT CN GE HK ID IL IN IQ IR JO JP KG KH KP KR KW KZ LA LB LK MM MN MO MV MY NP OM PH PK PS '
          'QA SA SG SY TH TJ TL TM TR TW UZ VN YE',
    'AF': 'AO BF BI BJ BW CD CF CG CI CM CV DJ DZ EG EH ER ET GA GH GM GN GQ GW KE KM LR LS LY MA MG ML MR MU MW MZ NA NE '
          'NG RE RW SC SD SH SL SN SO SS ST SZ TD TG TN TZ UG YT ZA ZM ZW',
    'NA': 'AG AI AW BB BL BM BQ BS BZ CA CR CU CW DM DO GD GL GP GT HN HT JM KN KY LC MF MQ MS MX NI PA PM PR SV SX TC TT '
          'US VC VG VI',
    'SA': 'AR BO BR CL CO EC FK GF GY PE PY SR UY VE',
    'OC': 'AS AU CK FJ FM GU KI MH MP NC NF NR NU NZ PF PG PN PW SB TK TO TV VU WF WS',
    'AN': 'AQ BV GS HM TF',
}
CONTINENT = {c: k for k, v in _CONTINENTS.items() for c in v.split()}
# Mirrors that aren't h-vault-mirror installs (the network's first ones) say where they are in their name
_NAMED = {'UK': 'GB', 'United Kingdom': 'GB', 'England': 'GB', 'Wales': 'GB', 'Scotland': 'GB', 'Germany': 'DE',
          'France': 'FR', 'Netherlands': 'NL', 'USA': 'US', 'US': 'US', 'Canada': 'CA', 'Poland': 'PL', 'Italy': 'IT',
          'Spain': 'ES', 'Sweden': 'SE', 'Finland': 'FI', 'Australia': 'AU', 'Japan': 'JP', 'India': 'IN', 'Brazil': 'BR'}


def my_country():
    """This box's country, from Cloudflare's view of our address. Asked once a day."""
    st = load_state()
    loc = st.get('location') or {}
    if loc.get('country') and time.time() - loc.get('at', 0) < 86400:
        return loc['country']
    country = loc.get('country') or 'XX'
    try:
        trace = fetch('https://h-vault.toaster.quest/cdn-cgi/trace', timeout=15).decode()
        country = (re.search(r'^loc=([A-Z]{2})$', trace, re.M) or [None, country])[1]
    except Exception:
        pass
    update_state(lambda s: s.update(location={'country': country, 'continent': CONTINENT.get(country, ''),
                                              'at': int(time.time())}))
    with open(os.path.join(STATIC, '_hidden', 'location.json'), 'w') as f:
        json.dump({'country': country, 'continent': CONTINENT.get(country, '')}, f)
    return country


def rank(origin, path):
    return hashlib.sha256(f'{origin}|{path}'.encode()).digest()


def coverage(bundle, me, signed=()):
    """{path: (copies in my country, in my continent, anywhere, and the same three counting only mirrors that outrank
    this one for that file)} across the other mirrors, from each one's own /_hidden/files.json and location.json.
    Cached for 6 hours. Mirrors' lists are unsigned, so only paths in the signed list (signed) are counted.

    The ranking stops two mirrors with the same file from both dropping it (and then both fetching it again): for
    each file the mirrors are ordered by a hash of their address and the file's name, and a mirror only lets go of a
    file it has when one that outranks it has it too. Every mirror works out the same order, with no talking."""
    cache = os.path.join(DATA, 'coverage.json')
    try:
        with open(cache) as f:
            c = json.load(f)
        if time.time() - c['at'] < 6 * 3600 and c['me'] == me and c.get('v') == 3:
            return {p: tuple(v) for p, v in c['files'].items()}
    except (FileNotFoundError, ValueError, KeyError):
        pass
    country = my_country()
    continent = CONTINENT.get(country, '')
    mine = public_origin(load_state()['setup'])
    out = {}
    for m in real_mirrors(bundle):
        if m['origin'] in (mine, bundle.get('hub')):
            continue
        try:
            # A hostile mirror controls these two files, so one bad answer skips that mirror and nothing else
            theirs = json.loads(fetch(m['origin'] + '/_hidden/files.json', timeout=60, limit=MIRROR_LIST_MAX))['files']
            if not isinstance(theirs, dict):
                continue
            try:
                where = json.loads(fetch(m['origin'] + '/_hidden/location.json', timeout=15)).get('country', '')
            except Exception:
                named = re.search(r'\(([^)]+)\)\s*$', m['label'])
                where = _NAMED.get(named[1].strip(), '') if named else ''
            if not (isinstance(where, str) and len(where) == 2):
                where = ''
            here, near = int(where == country and country != 'XX'), int(bool(continent) and CONTINENT.get(where) == continent)
            for p in theirs:
                if not (isinstance(p, str) and p in signed):
                    continue
                a, b, w, ha, nb, wa = out.get(p, (0, 0, 0, 0, 0, 0))
                up = int(rank(m['origin'], p) > rank(mine or me, p))
                out[p] = (a + here, b + near, w + 1, ha + here * up, nb + near * up, wa + up)
        except Exception:
            continue
    with open(cache + '.tmp', 'w') as f:
        json.dump({'at': time.time(), 'me': me, 'v': 3, 'files': out}, f)
    os.replace(cache + '.tmp', cache)
    return out


def is_source(path):
    return path.startswith('dl4.htc.com/')


def wanted(setup, files, popular, bundle=None, fast=None):
    """Paths to keep: the network's files, plus "_fast/<folder>/<name>.tar.zst" fast-mode copies if fast mode is on.
    fast = {original path: [fast name, size, sha256]} from the signed file list."""
    fast = fast if setup.get('fast') else {}
    shared = setup.get('fast_space', 'shared') == 'shared'      # fast copies count in the size the owner picked

    def cost(p):
        return files[p][0] + (fast[p][1] if shared and p in fast else 0)

    order = [p for p in popular if p in files]
    if setup['what'] == 'everything':
        return order + [fast_path(p, fast[p]) for p in order if p in fast]
    site = [p for p in order if not is_source(p)]
    if setup['what'] == 'website':
        return site
    cap = int(float(setup.get('cap_gb', 50)) * 1e9) - sum(files[p][0] for p in site)
    out = list(site)
    if setup['what'] == 'auto':
        # What helps the network most: first files no mirror on this continent has, then ones nobody in this country
        # has, then the ones with fewest copies anywhere; popular phones first among equals. For a file already here,
        # only copies on mirrors that outrank this one count (see coverage), so duplicates settle instead of swapping.
        cov = coverage(bundle, public_origin(setup) or 'private', files)
        pos = {p: i for i, p in enumerate(order)}

        def need(p):
            c = cov.get(p, (0,) * 6)
            here, near, anywhere = c[3:] if have_ok(p, files[p]) else c[:3]
            return (near > 0, here > 0, anywhere, pos[p])
        for p in sorted((p for p in order if is_source(p)), key=need):
            if cost(p) <= cap:
                cap -= cost(p)
                out.append(p)
    else:
        for p in order:
            if is_source(p):
                if cost(p) > cap:
                    break                       # stop at the cap, so the most popular phones come first
                cap -= cost(p)
                out.append(p)
    return out + [fast_path(p, fast[p]) for p in out if p in fast]


def fast_path(original, entry):
    """Where a fast-mode copy lives on every mirror: /_fast/<the original's folder>/<name>.tar.zst"""
    return '_fast/' + os.path.dirname(original) + '/' + entry[0]


def local_path(path):
    """Where a listed path lives on disk; refuses anything that would land outside its own folder."""
    base, rel = (FAST, path[6:]) if path.startswith('_fast/') else (FILES, path)
    result = os.path.join(base, rel)
    if not safe_rel(rel) or not os.path.realpath(result).startswith(os.path.realpath(base) + os.sep):
        raise ValueError(f'path outside its folder: {path[:80]}')
    return result


def have_ok(path, meta):
    """A file counts as here if its size and mtime match (they are set only after the SHA-256 was checked). A fast
    copy counts if its size and the SHA-256 in the .json next to it match (written only after the check)."""
    if path.startswith('_fast/'):
        try:
            with open(local_path(path) + '.json') as f:
                j = json.load(f)
            return os.path.getsize(local_path(path)) == meta[0] == j['size'] and j['sha256'] == meta[2]
        except (OSError, ValueError, KeyError):
            return False
    try:
        s = os.stat(local_path(path))
    except FileNotFoundError:
        return False
    return s.st_size == meta[0] and int(s.st_mtime) == int(meta[1])


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def speed_test(mirrors):
    """Download each mirror's 2 MB speed-test file; fastest first."""
    results = []
    for m in mirrors:
        t = time.monotonic()
        try:
            n = len(fetch(m['origin'] + '/_hidden/speedtest.bin', timeout=20))
            mbps = n * 8 / max(time.monotonic() - t, 0.001) / 1e6
        except Exception:
            mbps = 0.0
        results.append({**m, 'mbps': round(mbps, 1)})
    return sorted(results, key=lambda r: -r['mbps'])


def fast_mirrors(bundle):
    """Mirrors that have fast copies (the hub always does), from their files.json; cached for 6 hours."""
    st = load_state()
    c = st.get('fast_mirrors') or {}
    if time.time() - c.get('at', 0) < 6 * 3600:
        return set(c['origins'])
    origins = set(HUB_SOURCES)
    for m in real_mirrors(bundle):
        try:
            if json.loads(fetch(m['origin'] + '/_hidden/files.json', timeout=60, limit=MIRROR_LIST_MAX)).get('fast'):
                origins.add(m['origin'])
        except Exception:
            pass
    update_state(lambda s: s.update(fast_mirrors={'at': time.time(), 'origins': sorted(origins)}))
    return origins


def best_bps(origins=None):
    """Download speed from the fastest mirror in the last speed test (only those in origins, if given), in bytes per
    second; 10 Mbit/s if there was no test (a mirror picked by hand)."""
    speeds = [r['mbps'] for r in progress.get('speed_test') or []
              if r.get('mbps') and (origins is None or r['origin'] in origins)]
    return max(speeds, default=10) * 125000


def sources_for(setup, bundle):
    mirrors = real_mirrors(bundle)
    hub = bundle.get('hub', 'https://h-vault.toaster.quest')
    me = public_origin(setup)       # never "download" from ourselves (a moved-in mirror is already on the list)
    files_mirrors = [m for m in mirrors if m['origin'] not in (hub, me)]
    if setup.get('source', 'auto') == 'auto':
        progress['phase'] = 'speed test'
        ranked = speed_test(files_mirrors)
        progress['speed_test'] = ranked
        order = [r['origin'] for r in ranked if r['mbps'] > 0]
    else:
        order = [setup['source']] + [m['origin'] for m in files_mirrors if m['origin'] != setup['source']]
    # Last resort: the network's merged site sends us to whichever mirror has the file (or fetches it from HTC)
    return order + [hub]


# Until HTC closes the site (31 December 2026), source files come straight from HTC, which spares the mirrors; they are
# the fallback. HTC's server only sends a file to a visitor coming from its downloads page. Files are checked against the
# network's signed SHA-256 wherever they come from.
HTC = 'https:/'                         # + '/dl4.htc.com/...'
HTC_REFERER = 'https://www.htcdev.com/devcenter/downloads'
HTC_CLOSES = 1798761600                 # 2027-01-01 00:00 UTC
HTC_GIVE_UP = 3                         # failures in a row before leaving HTC alone for the rest of this sync
htc_failures = 0


def from_htc(path):
    return is_source(path) and time.time() < HTC_CLOSES and htc_failures < HTC_GIVE_UP


def download(path, meta, sources):
    global htc_failures
    if from_htc(path):
        if download_from(path, meta, [HTC]):
            htc_failures = 0
            return True
        htc_failures += 1
        if htc_failures == HTC_GIVE_UP:
            log("HTC's server isn't answering properly: using the mirrors until the next sync")
    return download_from(path, meta, sources)


def download_from(path, meta, sources):
    size, mtime, sha = meta
    dest = local_path(path)
    part = os.path.join(INCOMING, path + '.part')
    os.makedirs(os.path.dirname(part), exist_ok=True)
    for origin in sources:
        have = os.path.getsize(part) if os.path.exists(part) else 0
        if have and have >= size:
            os.remove(part)                  # complete or too big, but it failed the checks last time
            have = 0
        headers = {'User-Agent': UA}
        if origin == HTC:
            headers['Referer'] = HTC_REFERER
        if have:
            headers['Range'] = f'bytes={have}-'
        url = origin + '/' + urllib.parse.quote(path)
        try:
            with OPENER.open(urllib.request.Request(url, headers=headers), timeout=60) as r:
                if have and r.status != 206:
                    have = 0                 # mirror ignored the range: start again
                ctype = r.headers.get('Content-Type', '')
                if 'text/html' in ctype and not path.endswith(('.html', '.htm', '/')):
                    continue                 # an error page dressed up as a file
                with open(part, 'ab' if have else 'wb') as f:
                    start, got = time.monotonic(), 0
                    # Never more than the file's size, whatever the mirror sends (an endless stream would fill the disk)
                    for block in iter(lambda: r.read(min(1 << 20, size - have - got)) if size - have - got > 0 else b'', b''):
                        f.write(block)
                        got += len(block)
                        progress['bytes_done'] = progress.get('bytes_base', 0) + have + got
                        progress['speed_bps'] = int(got / max(time.monotonic() - start, 0.001))
                        if time.monotonic() - start > STALL_WINDOW and got / (time.monotonic() - start) < SLOWEST_BPS:
                            raise TimeoutError('too slow')      # a trickle would hold the sync for days
        except (urllib.error.URLError, OSError, ValueError) as e:
            if getattr(e, 'code', None) not in (404, 410):
                log('download error', path, 'from', 'HTC' if origin == HTC else origin, str(e)[:100])
            continue
        if os.path.getsize(part) != size:
            continue
        if sha256_file(part) != sha:
            log('SHA-256 mismatch, discarded:', path, 'from', 'HTC' if origin == HTC else origin)
            os.remove(part)
            continue
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        os.utime(part, (mtime, mtime))
        os.replace(part, dest)
        if path.startswith('_fast/'):           # the page builder lists a fast copy only with this next to it
            with open(dest + '.json', 'w') as f:
                json.dump({'size': size, 'sha256': sha}, f)
        return True
    return False


# ---------- fast copies: make here or download? ----------

def zstd_version():
    try:
        return subprocess.run(['zstd', '-q', '-V'], capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ''


def compress_rate():
    """How many bytes of source this box packs per second at the fast copies' settings (zstd -19 --long=27, all
    cores): measured once on 24 MB of Python's own source code (much like the C in HTC's archives), then updated
    from real runs."""
    st = load_state()
    if st.get('compress_rate'):
        return st['compress_rate']
    sample, n = bytearray(), 0
    for root, _, names in os.walk(os.path.dirname(os.__file__)):
        for name in sorted(names):
            if name.endswith('.py') and len(sample) < 24 << 20:
                with open(os.path.join(root, name), 'rb') as f:
                    sample += f.read()
    t = time.monotonic()
    subprocess.run(['nice', '-n', '19', 'zstd', '-19', '--long=27', '-T0', '-q', '-c'], input=bytes(sample),
                   stdout=subprocess.DEVNULL, check=True)
    rate = len(sample) / max(time.monotonic() - t, 0.001)
    update_state(lambda s: s.update(compress_rate=rate))
    log(f'compression speed here: {rate / 1e6:.1f} MB/s of source')
    return rate


def enough_memory():
    """zstd -19 with a 128 MB window and a thread per core wants a couple of GB; small boxes always download instead."""
    try:
        with open('/proc/meminfo') as f:
            info = dict(l.split(':', 1) for l in f)
        return int(info['MemAvailable'].split()[0]) * 1024 > 3e9
    except (OSError, KeyError, ValueError):
        return False


def make_fast_here(path, meta, original, info, best_bps):
    """Make the fast copy from our own original instead of downloading it, if that's quicker and this box can make
    the exact same bytes (same zstd). Returns True if the copy is here and matches the signed SHA-256."""
    size, mtime, sha = meta
    raw, made_with = info
    if made_with != ZSTD or not enough_memory():
        return False
    rate = compress_rate()
    if raw / rate >= size / max(best_bps, 1):
        return False                        # downloading it is quicker
    progress.update(current=path + ' (making it here)')
    part = os.path.join(INCOMING, path + '.part')
    os.makedirs(os.path.dirname(part), exist_ok=True)
    t = time.monotonic()
    r = subprocess.run(['nice', '-n', '19', sys.executable, '-I', os.path.join(APP, 'repack-zst'),
                        local_path(original), part, '19'], capture_output=True, text=True)
    out = None
    try:
        out = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        pass
    if r.returncode or not out or out['sha256'] != sha or out['size'] != size:
        log('made a fast copy here but it does not match the signed one; downloading instead:', path)
        if os.path.exists(part):
            os.remove(part)
        return False
    elapsed = time.monotonic() - t
    update_state(lambda s: s.update(compress_rate=raw / max(elapsed, 0.001)))
    dest = local_path(path)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    os.utime(part, (mtime, mtime))
    os.replace(part, dest)
    with open(dest + '.json', 'w') as f:
        json.dump({'size': size, 'sha256': sha, 'raw': raw, 'zstd': ZSTD, 'made_here': True}, f)
    log(f'made fast copy here in {elapsed:.0f}s:', path)
    return True




class Restart(Exception):
    pass


def sync_once():
    global htc_failures
    htc_failures = 0
    st = load_state()
    setup = st['setup']
    bundle = current_bundle() or update_network()
    if not bundle:
        raise RuntimeError("couldn't reach any mirror to get the network's signed settings")
    progress['phase'] = 'getting the file list'
    files = master_files(bundle)
    served = os.path.join(STATIC, '_hidden', 'network.json')
    if not os.path.exists(served) or os.path.getmtime(served) < os.path.getmtime(NETWORK_FILE):
        pass_on()                   # e.g. after an update replaced the static folder: other mirrors check this copy
    fast = master_fast(bundle)
    fast_info = master_fast(bundle, 'fast_info')
    originals = {fast_path(p, e): p for p, e in fast.items()}
    want = wanted(setup, files, bundle['popular'], bundle, fast)
    # Fast copies get the same treatment as files: [size, mtime (the original's), sha256]
    files = dict(files, **{fast_path(p, e): [e[1], files[p][1], e[2]] for p, e in fast.items() if p in files})
    # Make room: files the network list has but this mirror no longer wants (a smaller size, or in Auto mode, files
    # other mirrors nearby now have, or fast mode turned off) are removed before new ones come in. Only files from the
    # network's list.
    keep = set(want)
    with file_lock:                 # not while the files are being moved
        for p in files:
            if p not in keep and (is_source(p) or p.startswith('_fast/')) and os.path.exists(local_path(p)):
                os.remove(local_path(p))
                if os.path.exists(local_path(p) + '.json'):
                    os.remove(local_path(p) + '.json')
                log('removed (no longer needed here):', p)
    sources = sources_for(setup, bundle)
    todo = [p for p in want if not have_ok(p, files[p])]
    total = sum(files[p][0] for p in want)
    progress.update(phase='downloading', files_total=len(want), files_done=len(want) - len(todo), bytes_total=total,
                    bytes_base=total - sum(files[p][0] for p in todo), error=None)
    progress['bytes_done'] = progress['bytes_base']
    last_index = time.monotonic()
    for p in todo:
        root = FILES                    # (the folder never changes while this runs: a move recreates the container)
        while shutil.disk_usage(root).free < files[p][0] + KEEP_FREE:      # (not holding file_lock: a move may be the cure)
            progress.update(phase='paused', error=f'Not enough free disk space for {p} ({files[p][0] / 1e9:.1f} GB)')
            time.sleep(300 if not moving.is_set() else 5)
        with file_lock:
            progress.update(phase='downloading', current=p, error=None)
            try:
                o = originals.get(p)
                # The original is already here (they come first), so the choice is: download the fast copy from the
                # fastest mirror that has fast copies, or make it here and check it against the signed SHA-256
                if o and o in fast_info and have_ok(o, files[o]) and make_fast_here(p, files[p], o, fast_info[o],
                                                                                     best_bps(fast_mirrors(bundle))):
                    progress['files_done'] += 1
                elif download(p, files[p], sources):
                    progress['files_done'] += 1
            except Exception as e:              # one bad file shouldn't stop the rest; it's retried on the next sync
                log('skipped', p, type(e).__name__, str(e)[:160])
            progress['bytes_base'] += files[p][0]
            if time.monotonic() - last_index > 600:
                reindex_wanted.set()
                last_index = time.monotonic()
    progress.update(phase='indexing', current=None)
    reindex()
    missing = [p for p in want if not have_ok(p, files[p])]
    progress.update(phase='up to date' if not missing else 'retrying later', missing=len(missing),
                    last_sync=int(time.time()))
    update_state(lambda s: s.setdefault('sync', {}).update(first_done=True, last=int(time.time())))
    if not missing:
        maybe_join()


def sync_loop():
    while True:
        if not load_state()['setup'].get('done'):
            progress['phase'] = 'waiting for setup'
            wake.wait(30)
            wake.clear()
            continue
        try:
            sync_once()
            wait = RESYNC_EVERY
        except Restart:
            wait = 0
        except Exception as e:
            log('sync failed:', e)
            progress.update(phase='error', error=str(e))
            wait = 600
        wake.wait(wait)
        wake.clear()


# ---------- listings ----------

def reindex():
    with index_lock:
        _reindex()


def _reindex():
    bundle = current_bundle()
    if bundle:
        write_config(bundle)
    env = dict(os.environ, HOME=HOME, H_VAULT_SRC=FILES, H_VAULT_OUT=LISTINGS, H_VAULT_STATIC=STATIC,
               H_VAULT_FAST=FAST, H_VAULT_PRE=os.path.join(DATA, 'pre'),
               H_VAULT_MERGED=os.path.join(DATA, 'merged'))
    with lock:
        r = subprocess.run([sys.executable, '-I', os.path.join(APP, 'h-vault-index')], env=env,
                           capture_output=True, text=True)
    log('index:', (r.stdout.strip().splitlines() or [''])[-1], r.stderr.strip()[-300:])


def index_loop():
    while True:
        reindex_wanted.wait()
        reindex_wanted.clear()
        try:
            reindex()
        except Exception as e:
            log('index failed:', e)


def seed_static():
    hidden = os.path.join(STATIC, '_hidden')
    os.makedirs(hidden, exist_ok=True)
    src = os.path.join(APP, 'static')
    for name in os.listdir(src):
        shutil.copy2(os.path.join(src, name), os.path.join(hidden, name))


# ---------- joining the network ----------

def public_origin(setup):
    return f"https://{setup['domain']}" if setup.get('public') and setup.get('domain') else None


def maybe_join():
    st = load_state()
    origin = public_origin(st['setup'])
    last = st.get('join', {})
    if not origin or last.get('status') in ('pending', 'accepted'):
        return
    if last.get('status') in ('denied', 'removed', 'error') and time.time() - last.get('at', 0) < 24 * 3600:
        return                          # don't keep asking the hub after a no: once a day is enough
    s = st['setup']
    n_files = n_dl = size = 0
    if s.get('reach') == 'free':        # the hub can't look at us until our address exists, so it takes our word for now
        n_files, n_dl, size = local_counts()
    key = st.get('join', {}).get('key') or secrets.token_urlsafe(24)   # proves later status checks come from us
    answer = post_json(JOIN_URL + '/request', {'origin': origin, 'label': s.get('label', ''), 'status_key': key,
                                                'free_name': s.get('free_name', '') if s.get('reach') == 'free' else '',
                                                'files': n_files, 'dlfiles': n_dl, 'gb': size / 1e9,
                                                'description': s.get('description', ''), 'version': VERSION,
                                                'xda_url': s.get('xda_url', ''), 'xda_name': s.get('xda_name', ''),
                                                'xda_code': st.get('xda_code', '') if s.get('xda_url') else ''})
    status = answer.get('status') or 'error'
    update_state(lambda st: st.update(join={'status': status, 'id': answer.get('id'), 'key': key,
                                            'message': answer.get('message') or answer.get('error'),
                                            'at': int(time.time())}))
    log('join request:', status, answer.get('message') or answer.get('error') or '')


def check_join(bundle):
    st = load_state()
    origin = public_origin(st['setup'])
    if not origin:
        return
    j = st.get('join', {})
    free = st['setup'].get('reach') == 'free'
    if any(m['origin'] == origin for m in real_mirrors(bundle)) and not (free and not os.path.exists(TUNNEL_TOKEN)):
        if j.get('status') != 'accepted':
            update_state(lambda s: s['join'].update(status='accepted', at=int(time.time())))
            log('this mirror is in the network list')
        if not free:
            return
    if j.get('id') and (j.get('status') == 'pending' or free and j.get('status') == 'accepted'):
        try:
            answer = json.loads(fetch(f"{JOIN_URL}/status/{urllib.parse.quote(j['id'])}"
                                      f"?key={urllib.parse.quote(j.get('key', ''))}", timeout=20))
            token = answer.pop('tunnel_token', None)
            if free and token and not os.path.exists(TUNNEL_TOKEN):
                check_tunnel_token(token)        # our free address exists now: connect to it
                apply_tunnel()
                log('free address ready:', origin)
            if free and answer.get('status') in ('removed', 'denied') and os.path.exists(TUNNEL_TOKEN):
                os.remove(TUNNEL_TOKEN)
                apply_tunnel()
            if answer.get('status') in ('denied', 'pending', 'accepted', 'removed'):
                update_state(lambda s: s['join'].update(
                    status=answer['status'], message=answer.get('message'),
                    xda_verified=bool(answer.get('xda_verified')), xda_name=s['setup'].get('xda_name', '')))
                if answer.get('xda_verified'):
                    reindex_wanted.set()        # {{operator}} now has a name
        except Exception:
            pass


# ---------- Caddy ----------

MIRROR = '''
(mirror) {
	# Files must reach people byte for byte as signed: no-transform stops a CDN in front (Cloudflare's orange cloud,
	# a free address) rewriting pages (it changes http:// links to https://) or recompressing them
	header Cache-Control no-transform
	@notSetup not path /_setup*       # the setup page must never be readable cross-origin
	header @notSetup Access-Control-Allow-Origin "*"
	header @notSetup Access-Control-Expose-Headers "Content-Range, Content-Length"
	@preflight method OPTIONS
	handle @preflight {
		header Access-Control-Allow-Headers "Range"
		header Access-Control-Allow-Methods "GET, HEAD"
		header Access-Control-Max-Age "86400"
		respond 204
	}
	handle /_hidden/* {
		header /_hidden/speedtest.bin Cache-Control "no-store, no-transform"
		root * {static}
		file_server
	}
	# Pages and listings have ready-made .br/.gz/.zst copies at maximum compression (smaller than compressing live)
	# Fast mode: recompressed .tar.zst copies, if the owner turned it on
	handle_path /_fast/* {
		root * {fast}
		file_server
	}
	@listing path */ */SHA256SUMS
	handle @listing {
		root * {listings}/current
		file_server {
			precompressed br zstd gzip
		}
	}
	@pre file {
		root {pre}
		try_files {path}
	}
	handle @pre {
		root * {pre}
		file_server {
			precompressed br zstd gzip
			index .no-index
		}
	}
	@dirNoSlash file {
		root {files}
		try_files {path}/
	}
	# Source files this mirror doesn't have: the network's merged site finds a mirror that does
	@notHere {
		path /dl4.htc.com/*
		not file {
			root {files}
			try_files {path} {path}/
		}
	}
	handle @notHere {
		header Cache-Control no-store
		redir {hub}{uri} 302
	}
	handle {
		redir @dirNoSlash {path}/ 308
		root * {files}
		file_server {
			index .no-index
		}
	}
}
'''


def render_caddyfile():
    st = load_state()
    bundle = current_bundle() or {}
    hub = bundle.get('hub', 'https://h-vault.toaster.quest')
    if not isinstance(hub, str) or not re.fullmatch(r'https://[a-z0-9.-]+', hub):
        hub = 'https://h-vault.toaster.quest'       # it goes into the Caddy config: nothing that could break out
    allow = ' '.join(['private_ranges'] + caddy_extra_nets())
    if LAN_PROXY:
        # A home server's dashboard (Umbrel, CasaOS...) opens the page through its own proxy on this network: believe
        # that proxy about who the visitor is, and still only let local visitors in
        out = ['{', f'\tadmin unix/{ADMIN_SOCKET}', '\tservers {', '\t\ttrusted_proxies static private_ranges', '\t}', '}']
        guard = [f'\t\t@outside not client_ip {allow}',
                 '\t\trespond @outside "The setup page only works from the local network." 403']
    else:
        out = ['{', f'\tadmin unix/{ADMIN_SOCKET}', '}']
        guard = [f'\t\t@outside not remote_ip {allow}',
                 '\t\trespond @outside "The setup page only works from the local network." 403',
                 # Behind a reverse proxy every visitor looks local, so anything that came through one is refused too
                 '\t\t@proxied expression `{http.request.header.X-Forwarded-For} != "" || {http.request.header.Forwarded} != "" '
                 '|| {http.request.header.X-Real-IP} != "" || {http.request.header.CF-Connecting-IP} != "" '
                 '|| {http.request.header.Via} != ""`',
                 '\t\trespond @proxied "The setup page only works from the local network, not through a proxy." 403']
    out += [MIRROR.replace('{static}', STATIC).replace('{pre}', os.path.join(DATA, 'pre')).replace('{fast}', FAST).replace('{listings}', LISTINGS).replace('{files}', FILES).replace('{hub}', hub),
            f'http://:{LAN_PORT} {{', *([f'\tbind {BIND}'] if BIND else []), '\thandle /_setup* {', *guard, f'\t\treverse_proxy 127.0.0.1:{API_PORT} {{', '\t\t\theader_up X-HVM-Key {env.HVM_API_KEY}', '\t\t}', '\t}']
    if not st['setup'].get('done'):
        out += ['\t@home path /', '\tredir @home /_setup/ 302']
    out += ['\timport mirror', '}']
    origin = public_origin(st['setup'])
    if origin:
        # Caddy answers on 80/443 itself (and gets the HTTPS certificate), or the owner's own reverse proxy forwards
        # https://<domain> to a plain-HTTP port here, or a Cloudflare Tunnel does (on 127.0.0.1 only). The setup page
        # is never on any of them.
        reach = st['setup'].get('reach', 'direct')
        if reach in ('tunnel', 'free'):
            out += [f'http://:{TUNNEL_PORT} {{', '\tbind 127.0.0.1']
        elif reach == 'proxy':
            out += [f"http://:{st['setup']['proxy_port']} {{", *([f'\tbind {BIND}'] if BIND else [])]
        else:
            out += [f"{st['setup']['domain']} {{"]
        out += ['\thandle /_setup* {', '\t\trespond 404', '\t}', '\timport mirror', '}']
    return '\n'.join(out) + '\n'


caddy = None
caddy_lock = threading.RLock()
_caddy_extra = None          # the extra networks the running Caddy config was rendered with


def caddy_extra_nets():
    """CIDRs (as strings) Caddy lets in on top of private_ranges: HVM_LAN always, and the public on-link subnets only
    while this machine is behind NAT. API.from_lan stays the real check; this only stops Caddy refusing them first."""
    nets, own = onlink()
    out = [str(n) for n in EXTRA_LAN]
    if nat_detected(own, seen_public_ip()):
        out += [str(n) for n in nets if not n.is_private and n.prefixlen >= (16 if n.version == 4 else 64)]
    return sorted(set(out))


def refresh_caddy_if_changed():
    """Re-apply Caddy when the trusted extra networks changed since the last apply (safe from a background thread)."""
    with caddy_lock:
        if caddy is not None and caddy_extra_nets() != _caddy_extra:
            apply_caddy()


def apply_caddy():
    with caddy_lock:
        _apply_caddy()


def _apply_caddy():
    global caddy, _caddy_extra
    _caddy_extra = caddy_extra_nets()
    text = render_caddyfile()
    with open(CADDYFILE, 'w') as f:
        f.write(text)
    env = dict(os.environ, XDG_DATA_HOME=os.path.join(DATA, 'caddy'), XDG_CONFIG_HOME=os.path.join(DATA, 'caddy'),
               HVM_API_KEY=API_KEY)
    if caddy is None or caddy.poll() is not None:
        caddy = subprocess.Popen(['caddy', 'run', '--config', CADDYFILE, '--adapter', 'caddyfile'], env=env)
    else:
        subprocess.run(['caddy', 'reload', '--config', CADDYFILE, '--adapter', 'caddyfile',
                        '--address', f'unix/{ADMIN_SOCKET}'], env=env)


tunnel = None


def apply_tunnel():
    """Run cloudflared while a tunnel token is saved; stop it otherwise. The token goes in through the environment,
    so it never shows in the process list."""
    global tunnel
    if tunnel and tunnel.poll() is None:
        tunnel.terminate()
        try:
            tunnel.wait(10)
        except subprocess.TimeoutExpired:
            tunnel.kill()
    tunnel = None
    progress.pop('tunnel', None)
    if not os.path.exists(TUNNEL_TOKEN):
        return
    with open(TUNNEL_TOKEN) as f:
        token = f.read().strip()
    tunnel = subprocess.Popen(['cloudflared', 'tunnel', '--no-autoupdate', '--metrics', '127.0.0.1:0', 'run'],
                              env=dict(os.environ, TUNNEL_TOKEN=token), stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE, text=True)
    progress['tunnel'] = 'connecting'
    threading.Thread(target=watch_tunnel, args=(tunnel,), daemon=True).start()


def watch_tunnel(proc):
    for line in proc.stderr:
        if 'Registered tunnel connection' in line:
            progress['tunnel'] = 'connected'
        elif any(x in line for x in ('Unauthorized', 'Invalid tunnel secret', 'Failed to get tunnel')):
            progress['tunnel'] = "Cloudflare doesn't recognise this token (was the tunnel deleted?)"
    if proc is tunnel:
        progress['tunnel'] = 'stopped; restarting in a minute'
        time.sleep(60)
        if proc is tunnel:
            apply_tunnel()


# ---------- setup page + API (local network only) ----------

XDA_PROFILE = re.compile(r'^https://(www\.)?xdaforums\.com/m/[a-z0-9_.-]+\.\d+/?$')
CODE_CHARS = 'ABCDEFGHJKMNPQRSTUVWXYZ23456789'   # no 0/O or 1/I/L to misread
HOSTNAME = re.compile(r'^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$')
SAFE_TEXT = re.compile(r'^[^|\r\n<>{}\[\]]*$')     # these would break the mirror list or the pages


def safe_text(s):
    """One printable line (isprintable also rules out Unicode line separators, which would split mirrors.txt)."""
    return isinstance(s, str) and bool(SAFE_TEXT.match(s)) and s.isprintable() and len(s.splitlines()) <= 1


def xda_code():
    """The code this mirror's owner puts on their XDA profile to prove it's theirs. Made once, kept."""
    st = load_state()
    if not st.get('xda_code'):
        code = 'HVM-' + ''.join(secrets.choice(CODE_CHARS) for _ in range(6))
        st = update_state(lambda s: s.setdefault('xda_code', code))
    return st['xda_code']


def info():
    code = xda_code()
    st = load_state()
    bundle = current_bundle()
    d = shutil.disk_usage(FILES)
    out = {'version': VERSION, 'setup': st['setup'], 'join': {k: v for k, v in st.get('join', {}).items() if k != 'key'}, 'network': bool(bundle), 'xda_code': code,
           'network_intro': (bundle or {}).get('intro.html', ''),
           'lan_port': LAN_PORT, 'tunnel_port': TUNNEL_PORT, 'has_tunnel_token': os.path.exists(TUNNEL_TOKEN), 'disk_free': d.free, 'disk_total': d.total,
           # the network's merged site is used automatically as the last resort, so it isn't offered as a choice
           'mirrors': [m for m in real_mirrors(bundle) if m['origin'] != (bundle or {}).get('hub')]}
    if bundle:
        try:
            files = master_files(bundle)
            order = [p for p in bundle['popular'] if p in files]
            out['size_everything'] = sum(files[p][0] for p in order)
            out['size_website'] = sum(files[p][0] for p in order if not is_source(p))
            out['popular_sizes'] = [files[p][0] for p in order if is_source(p)]
        except Exception as e:
            out['files_error'] = str(e)
    return out


move_state = {'id': None}


def move_pending():
    """A storage move was asked for and the host helper hasn't answered yet (shows 'moving files' straight away)."""
    if not (moving.is_set() or os.path.exists(REQUEST_FILE)):
        return False
    rid = move_state.get('id')
    return not (rid and read_json(RESULT_FILE, {}).get('id') == rid)


def start(body):
    new_storage = check_storage(body.get('storage') or '')
    change = new_storage != STORE_TARGET
    with lock:                                   # check and set together: two requests can't both start a move
        if moving.is_set():
            raise ValueError('The files are being moved to another drive. Wait for that to finish first.')
        if change:
            move_state['id'] = None
            moving.set()
    try:
        out = _start(body)
    except BaseException:
        if change:
            moving.clear()
        raise
    if change:
        threading.Thread(target=request_store, args=(new_storage,), daemon=True).start()
    return out


def _start(body):
    what = body.get('what')
    if what not in ('auto', 'everything', 'website', 'popular'):
        raise ValueError('Pick what to download.')
    cap = float(body.get('cap_gb') or 50)
    if not math.isfinite(cap) or not 0 < cap < 1e6:
        raise ValueError('size must be a number of GB')
    setup = {'done': True, 'what': what, 'cap_gb': cap, 'source': body.get('source') or 'auto',
             'public': bool(body.get('public')), 'fast': bool(body.get('fast')) and what != 'website',
             'fast_space': 'extra' if body.get('fast_space') == 'extra' else 'shared'}
    setup.update(check_intro(body))
    old = load_state()['setup']
    setup['storage'] = STORE_TARGET           # changes only once the host has moved the files (see request_store)
    bundle = current_bundle()
    if setup['source'] != 'auto' and setup['source'] not in [m['origin'] for m in real_mirrors(bundle)]:
        raise ValueError('That mirror is not in the network list.')
    if setup['public']:
        if body.get('reach') == 'free':
            name = str(body.get('free_name', '')).strip().lower()
            if not FREE_NAME.fullmatch(name):
                raise ValueError('Pick a name for your free address: 3 to 30 letters, digits or dashes.')
            body = dict(body, domain=f'hvm-{name}.{FREE_DOMAIN}')
            setup['free_name'] = name
        domain = str(body.get('domain', '')).strip().lower().rstrip('.')
        label = str(body.get('label', '')).strip()
        desc = str(body.get('description', '')).strip()
        if not HOSTNAME.match(domain):
            raise ValueError('Enter the domain name this mirror will be reachable at, like mirror.example.com.')
        if not (2 <= len(label) <= 40) or not safe_text(label):
            raise ValueError('Give the mirror a name of 2 to 40 characters, without | < > { } [ ].')
        if len(desc) > 160 or not safe_text(desc):
            raise ValueError('Keep the description under 160 characters, without | < > { } [ ].')
        setup.update(domain=domain, label=label, description=desc)
        setup['reach'] = reach = body.get('reach', 'direct')
        if reach not in ('direct', 'proxy', 'tunnel', 'free'):
            raise ValueError('Pick how visitors reach the mirror.')
        if reach == 'tunnel':
            check_tunnel_token(str(body.get('tunnel_token', '')).strip())
        if reach == 'proxy':
            try:
                port = int(body['proxy_port'])
            except (TypeError, ValueError):
                port = 0
            if not 1024 <= port <= 65535 or port in (LAN_PORT, API_PORT, TUNNEL_PORT):
                raise ValueError(f'Pick a port for your reverse proxy between 1024 and 65535, other than {LAN_PORT}, '
                                 f'{API_PORT} and {TUNNEL_PORT} (this mirror uses those).')
            setup['proxy_port'] = port
        if reach not in ('tunnel', 'free') and os.path.exists(TUNNEL_TOKEN):
            os.remove(TUNNEL_TOKEN)
        xda_url = str(body.get('xda_url', '')).strip()
        if xda_url:
            xda_name = str(body.get('xda_name', '')).strip()
            if not XDA_PROFILE.match(xda_url.lower()):
                raise ValueError('That XDA link should look like https://xdaforums.com/m/yourname.12345/ (open your '
                                 'profile on XDA and copy the address).')
            if not (2 <= len(xda_name) <= 50) or not safe_text(xda_name):
                raise ValueError('Enter your XDA username exactly as XDA shows it.')
            setup.update(xda_url=xda_url, xda_name=xda_name)
    if not setup['public'] and os.path.exists(TUNNEL_TOKEN):
        os.remove(TUNNEL_TOKEN)
    if public_origin(old) != public_origin(setup):
        # A new address is a new join request; a free address's tunnel belongs to the old name
        if old.get('reach') == 'free' and os.path.exists(TUNNEL_TOKEN):
            os.remove(TUNNEL_TOKEN)
        update_state(lambda st: st.update(join={'status': 'none'}))
    elif setup.get('reach') == 'free' and old.get('reach') == 'tunnel' and os.path.exists(TUNNEL_TOKEN):
        os.remove(TUNNEL_TOKEN)         # their own tunnel's token, not the network's
    update_state(lambda st: st.update(setup=setup))
    apply_caddy()
    apply_tunnel()
    wake.set()
    return {'ok': True}


def request_store(new_storage):
    """Background: ask the host helper to move the files to the drive picked, with the sync paused, and wait. It
    writes move-progress.json while it works. On success it recreates this container with the new /store mount, so this
    process is stopped soon after; on failure the files stay where they were and the setting is not changed."""
    rid = secrets.token_hex(8)
    move_state['id'] = rid
    try:
        with file_lock, index_lock:            # waits for the file being downloaded, and for a page build
            progress.update(phase='moving files', bytes_done=0, bytes_total=0, files_total=0, files_done=0,
                            current=None, speed_bps=0, error=None)
            for f in (RESULT_FILE, MOVE_PROGRESS_FILE):
                if os.path.exists(f):
                    os.remove(f)
            tmp = REQUEST_FILE + '.tmp'
            with open(tmp, 'w') as f:
                json.dump({'storage': new_storage, 'id': rid}, f)
            os.replace(tmp, REQUEST_FILE)
            waited = time.monotonic()
            while True:
                res = read_json(RESULT_FILE, {})
                if res.get('id') == rid:
                    break
                p = read_json(MOVE_PROGRESS_FILE, None)
                if isinstance(p, dict):
                    waited = time.monotonic()
                    progress.update(bytes_done=p.get('bytes_done', 0), bytes_total=p.get('bytes_total', 0))
                elif time.monotonic() - waited > 180:
                    try:
                        os.remove(REQUEST_FILE)
                    except FileNotFoundError:
                        pass
                    raise RuntimeError("the host helper didn't answer (is the h-vault-mirror-apply.path unit running?)")
                time.sleep(1)
            if not res.get('ok'):
                p = read_json(MOVE_PROGRESS_FILE, {})
                raise RuntimeError(res.get('error') or p.get('error') or 'the host helper refused')
            log('the host is switching this mirror to', new_storage or 'the main drive')
            progress.update(phase='restarting')
            while True:                        # the container is recreated now; stay paused until this process ends
                time.sleep(60)
    except Exception as e:
        log('moving the files failed:', e)
        progress.update(phase='error', error=f"Couldn't move the files, they are still where they were: {e}")
    finally:
        moving.clear()
        wake.set()


def check_tunnel_token(token):
    """Save a Cloudflare Tunnel token (a secret: kept in its own file, never sent back to the page). Blank keeps the
    saved one."""
    if not token:
        if os.path.exists(TUNNEL_TOKEN):
            return
        raise ValueError("Paste your Cloudflare Tunnel's token.")
    token = token.split()[-1]                 # they may paste the whole "cloudflared ... --token <token>" command
    try:
        t = json.loads(base64.b64decode(token + '=' * (-len(token) % 4)))
        assert all(t.get(k) for k in ('a', 't', 's'))
    except Exception:
        raise ValueError("That doesn't look like a Cloudflare Tunnel token. Copy the long text after --token.")
    fd = os.open(TUNNEL_TOKEN + '.tmp', os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(token)
    os.replace(TUNNEL_TOKEN + '.tmp', TUNNEL_TOKEN)


def check_intro(body):
    mode = body.get('intro_mode', 'network')
    if mode not in INTRO_MODES:
        raise ValueError('Pick how to write the page.')
    src = str(body.get('intro_src', ''))
    if len(src) > 200_000:
        raise ValueError('That page is too long (200 KB at most).')
    if mode != 'network' and not src.strip():
        raise ValueError('The page is empty. Write something, or use the network\'s page.')
    return {'intro_mode': mode, 'intro_src': src if mode != 'network' else ''}


def preview(body):
    """The intro as it will look, with the logo in place, for the setup page's preview."""
    c = check_intro(body)
    bundle = current_bundle() or {}
    st = load_state()
    if body.get('label'):
        st['setup']['label'] = str(body['label'])[:40]
    out = render_intro(bundle, st, c['intro_mode'], c['intro_src'])
    return {'html': out.replace('{{logo}}', bundle.get('logo.html', ''))}


# ---------- who counts as "on the local network" ----------

SKIP_IFACE = re.compile(r'^(lo|podman|cni|veth|docker|br-|virbr)')
CGNAT = ipaddress.ip_network('100.64.0.0/10')


def parse_lan_setting(text):
    """HVM_LAN: comma-separated CIDRs that are always trusted. A bad entry is dropped (and logged), never guessed at."""
    out = []
    for part in (text or '').split(','):
        part = part.strip()
        if not part:
            continue
        try:
            if '/' not in part:
                raise ValueError('needs a prefix length')
            n = ipaddress.ip_network(part, strict=True)
            if n.prefixlen == 0:
                raise ValueError('too wide')
            out.append(n)
        except ValueError as e:
            log('ignoring HVM_LAN entry', repr(part), '-', e)
    return out


EXTRA_LAN = parse_lan_setting(os.environ.get('HVM_LAN', ''))


def _scan_ip_json():
    """(on-link networks, own addresses) from `ip -j addr`, or None if that isn't available."""
    try:
        data = json.loads(subprocess.run(['ip', '-j', 'addr'], capture_output=True, timeout=5, check=True).stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    nets, own = [], set()
    for ifc in data:
        if SKIP_IFACE.match(ifc.get('ifname', '')):
            continue
        for a in ifc.get('addr_info', []):
            try:
                i = ipaddress.ip_interface(f"{a['local']}/{a['prefixlen']}")
            except (KeyError, ValueError):
                continue
            own.add(i.ip)
            nets.append(i.network)
    return nets, own


def _scan_proc():
    nets, own = [], set()
    try:
        with open('/proc/net/route') as f:
            for line in f.read().splitlines()[1:]:
                c = line.split()
                if len(c) < 8 or SKIP_IFACE.match(c[0]):
                    continue
                flags = int(c[3], 16)
                dest, gw, mask = (ipaddress.ip_address(int.from_bytes(bytes.fromhex(x), 'little')) for x in (c[1], c[2], c[7]))
                if flags & 1 and flags & 2 == 0 and int(gw) == 0 and int(mask) != 0:      # up, not via a gateway
                    nets.append(ipaddress.ip_network(f'{dest}/{mask}', strict=False))
    except (OSError, ValueError):
        pass
    try:
        with open('/proc/net/fib_trie') as f:
            last = None
            for line in f:
                m = re.match(r'\s*\|-- (\d+\.\d+\.\d+\.\d+)', line)
                if m:
                    last = m.group(1)
                elif '/32 host LOCAL' in line and last:
                    own.add(ipaddress.ip_address(last))
    except (OSError, ValueError):
        pass
    try:
        with open('/proc/net/if_inet6') as f:
            for line in f:
                c = line.split()
                if len(c) < 6 or SKIP_IFACE.match(c[5]) or int(c[3], 16) & 0x20:     # link-local scope
                    continue
                i = ipaddress.ip_interface(f"{':'.join(c[0][k:k + 4] for k in range(0, 32, 4))}/{int(c[2], 16)}")
                own.add(i.ip)
                nets.append(i.network)
    except (OSError, ValueError):
        pass
    return nets, own


_onlink = {'at': 0.0, 'nets': [], 'own': set()}


def onlink(now=None):
    """(networks this machine is directly attached to, its own addresses). Cached for 60 seconds."""
    now = time.monotonic() if now is None else now
    if now - _onlink['at'] > 60:
        nets, own = _scan_ip_json() or _scan_proc()
        nets = [n for n in nets if not (n.version == 4 and n.subnet_of(CGNAT)) and not n.is_link_local]
        _onlink.update(at=now, nets=nets, own=own)
    return _onlink['nets'], _onlink['own']


_seen = {'ip': None, 'at': 0.0, 'busy': False}      # our public address as the join server sees it


def seen_public_ip():
    """Cached for an hour in state.json; a lookup runs in the background so a request is never held up by it."""
    now = time.time()
    if _seen['at'] == 0.0:
        c = load_state().get('public_ip') or {}
        if isinstance(c.get('at'), (int, float)):
            _seen.update(ip=c.get('ip'), at=c['at'])
    if now - _seen['at'] > 3600 and not _seen['busy'] and now - _seen.get('tried', 0) > 300:
        _seen.update(busy=True, tried=now)
        threading.Thread(target=_lookup_public_ip, daemon=True).start()
    try:
        return ipaddress.ip_address(_seen['ip']) if _seen['ip'] and now - _seen['at'] <= 3600 else None
    except ValueError:
        return None


def _lookup_public_ip():
    try:
        ip = str(ipaddress.ip_address(json.loads(fetch(f'{JOIN_URL}/ip', timeout=10, limit=1024))['ip']))
        _seen.update(ip=ip, at=time.time())
        update_state(lambda st: st.update(public_ip={'ip': ip, 'at': _seen['at']}))
        refresh_caddy_if_changed()
    except Exception as e:
        log("couldn't look up this machine's public address (the setup page stays private-network only):", e)
    finally:
        _seen['busy'] = False


def nat_detected(own, public):
    """True when our public address, as seen from outside, is an IPv4 one that isn't one of our own (we're behind NAT)."""
    return public is not None and public.version == 4 and public not in own


def lan_trusted(a, nets, own, public, extra=()):
    """May a client at address a use the setup page? Private, loopback and link-local always; HVM_LAN always; a client
    in a PUBLIC on-link subnet only when this machine sits behind NAT (its public address, as seen from outside, isn't
    one of its own), so a VPS that really holds a public address never trusts its neighbours. Public IPv6 subnets also
    need that NAT sign from IPv4 (a home router) and must be /64 or narrower."""
    if a.version == 6 and a.ipv4_mapped:
        a = a.ipv4_mapped
    if any(a in n for n in extra):
        return True
    if a.is_private or a.is_loopback or a.is_link_local:
        return True
    if not any(a in n for n in nets):
        return False
    return nat_detected(own, public) and any(a in n and n.prefixlen >= (16 if n.version == 4 else 64) for n in nets)


class API(http.server.BaseHTTPRequestHandler):
    server_version = f'h-vault-mirror/{VERSION}'
    timeout = 60                # a client that stops sending must not hold a thread for ever

    def log_message(self, fmt, *args):
        pass

    def from_lan(self):
        # Through Caddy only (see API_KEY)
        if not hmac.compare_digest(self.headers.get('X-HVM-Key') or '', API_KEY):
            return False
        # DNS rebinding: a website could point its own name at this box and use the visitor's browser to change the
        # settings. Only answer to names a person would type on their own network.
        host = urllib.parse.urlsplit('//' + (self.headers.get('Host') or '')).hostname or ''
        try:
            ipaddress.ip_address(host)
        except ValueError:
            # (a name without a dot can't be a website's)
            if '.' in host and host != 'localhost' and not host.endswith(('.local', '.localhost', '.lan', '.home.arpa')):
                return False
        ip = (self.headers.get('X-Forwarded-For') or '').split(',')[0].strip()
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            return False
        nets, own = onlink()
        return lan_trusted(a, nets, own, seen_public_ip(), EXTRA_LAN)

    def send(self, code, body, ctype='application/json'):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self.from_lan():
            return self.send(403, {'error': 'local network only'})
        path = urllib.parse.urlsplit(self.path).path
        if path in ('/_setup', '/_setup/'):
            return self.page('index.html', 'text/html; charset=utf-8')
        if path in ('/_setup/setup.js', '/_setup/tiptap.js'):
            return self.page(path.rsplit('/', 1)[1], 'text/javascript; charset=utf-8')
        if path == '/_setup/api/info':
            return self.send(200, info())
        if path == '/_setup/api/drives':
            return self.send(200, drives())
        if path == '/_setup/api/status':
            prog = dict(progress)
            if move_pending():
                prog.update(phase='moving files', bytes_done=0, bytes_total=0, error=None)
            return self.send(200, {**prog, 'join': {k: v for k, v in load_state().get('join', {}).items() if k != 'key'}})
        self.send(404, {'error': 'not found'})

    def page(self, name, ctype):
        with open(os.path.join(APP, 'setup', name), 'rb') as f:
            self.send(200, f.read(), ctype)

    def do_POST(self):
        if not self.from_lan():
            return self.send(403, {'error': 'local network only'})
        # Only this page may change anything: a JSON body from the same host (another site can't send that)
        origin = self.headers.get('Origin')
        if (self.headers.get('Content-Type') or '').split(';')[0].strip().lower() != 'application/json' or (
                origin and urllib.parse.urlsplit(origin).netloc != self.headers.get('Host')):
            return self.send(403, {'error': 'not from the setup page'})
        try:
            body = json.loads(self.rfile.read(max(0, min(int(self.headers.get('Content-Length') or 0), 65536))) or b'{}')
            path = urllib.parse.urlsplit(self.path).path
            if path == '/_setup/api/speedtest':
                return self.send(200, speed_test(real_mirrors(current_bundle())))
            if path == '/_setup/api/name':
                name = str(body.get('name', '')).strip().lower()
                if not FREE_NAME.fullmatch(name):
                    return self.send(200, {'available': False, 'why': '3 to 30 letters, digits or dashes'})
                try:
                    return self.send(200, json.loads(fetch(f'{JOIN_URL}/name/{name}', timeout=15)))
                except Exception:
                    return self.send(200, {'available': None, 'host': f'hvm-{name}.{FREE_DOMAIN}'})
            if path == '/_setup/api/preview':
                return self.send(200, preview(body))
            if path == '/_setup/api/start':
                return self.send(200, start(body))
            if path == '/_setup/api/reopen':
                update_state(lambda st: st['setup'].update(done=False))
                apply_caddy()
                return self.send(200, {'ok': True})
            self.send(404, {'error': 'not found'})
        except ValueError as e:
            self.send(400, {'error': str(e)})


# ---------- main ----------

def caddy_watch_loop():
    """The on-link networks can change (cached 60 s): re-apply Caddy only when the trusted list actually differs."""
    while True:
        time.sleep(60)
        try:
            refresh_caddy_if_changed()
        except Exception as e:
            log('refreshing the Caddy allow-list failed:', e)


def main():
    for d in (LISTINGS, STATIC, HOME):
        os.makedirs(d, exist_ok=True)
    apply_store()
    os.makedirs(RUN_DIR, mode=0o700, exist_ok=True)
    os.chmod(RUN_DIR, 0o700)          # also when it already existed with looser rights
    # The container says where the files are (a /store mount, or not); the saved setting follows it, so an interrupted
    # or finished move by the host helper can't leave the two disagreeing
    update_state(lambda st: st['setup'].update(storage=STORE_TARGET))
    for f in (REQUEST_FILE, MOVE_PROGRESS_FILE):
        if os.path.exists(f):
            os.remove(f)            # a request from before a restart is not ours any more
    seed_static()
    log(f'h-vault-mirror {VERSION} starting; setup page on port {LAN_PORT}')
    global ZSTD
    ZSTD = zstd_version()
    try:
        update_network()
    except Exception as e:
        log('first network update failed (will retry):', e)
    # Pages first, in the background: with files already on disk (moving a mirror into the kit) the first index hashes
    # all of them, which can take a while, and the setup page shouldn't wait for that
    reindex_wanted.set()
    seen_public_ip()                  # start the lookup now, so the setup page is open to a home network at once
    apply_caddy()
    apply_tunnel()
    for fn in (network_loop, sync_loop, index_loop, join_loop, caddy_watch_loop):
        threading.Thread(target=fn, daemon=True).start()

    def stop(*_):
        for proc in (caddy, tunnel):
            if proc and proc.poll() is None:
                proc.terminate()
        sys.exit(0)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    http.server.ThreadingHTTPServer(('127.0.0.1', API_PORT), API).serve_forever()


if __name__ == '__main__':
    main()
