'use strict';
const $ = (id) => document.getElementById(id);
const GB = 1e9;
const gb = (n) => (n / GB).toFixed(n < 10 * GB ? 1 : 0) + ' GB';
const htcOpen = Date.now() < Date.UTC(2027, 0);      // until then source files come from HTC first (see hvm.py)
let info = null;
let drives = [];          // from /api/drives: {path, label, default, free_gb, total_gb, current}

// Free space of the drive picked in the list (before anything is picked: this computer's main drive)
function chosenDrive() {
  const sel = document.querySelector('input[name=drive]:checked');
  return drives.find((d) => d.path === (sel && sel.value)) || drives.find((d) => d.current) || drives[0];
}
const driveFree = (d) => (d ? d.free_gb * GB : info.disk_free);
const usableDrives = () => drives.filter((d) => !d.full);
const mostFree = () => usableDrives().reduce((a, d) => (d.free_gb > a.free_gb ? d : a), usableDrives()[0] || drives[0]);
const NO_DRIVES = 'None of the drives are supported for installation. The mirror needs a drive of at least 20 GB with at least 1 GB free.';
const driveText = (d) => (d ? `${d.label}: ${d.free_gb} GB free of ${d.total_gb} GB${d.full ? ' (full)' : ''}` : 'None available');

function fillDrives(preferred) {
  if (!drives.length) {
    const p = document.createElement('p');
    p.className = 'warn';
    p.textContent = NO_DRIVES;
    $('drives').replaceChildren(p);
    return;
  }
  const pick = preferred || mostFree();
  $('drives').replaceChildren(...drives.map((d) => {
    const label = document.createElement('label'), input = document.createElement('input'), span = document.createElement('span');
    const small = document.createElement('small');
    label.className = 'opt';
    input.type = 'radio';
    input.name = 'drive';
    input.value = d.path;
    input.checked = d === pick;
    span.append(d.label + ' ');
    small.textContent = `${d.free_gb} GB free of ${d.total_gb} GB` + (d.full ? ' (full)' : '');
    span.append(small);
    label.append(input, span);
    return label;
  }));
}
// What goes in the start request: '' means this computer's main drive
const storageValue = (d) => (!d || d.default ? '' : d.path);

// ---- the intro editor: Visual (Tiptap) and HTML share one text; Markdown has its own ----
let mode = 'visual', editor = null, htmlText = '', mdText = '', previewTimer = 0, started = false;

function currentText() {
  if (mode === 'visual') return editor ? editor.getHTML() : htmlText;
  return $('code').value;
}

function setMode(next) {
  if (started) {          // keep what was typed in the mode we're leaving
    if (mode === 'visual') htmlText = currentText();
    else if (mode === 'html') htmlText = $('code').value;
    else mdText = $('code').value;
  }
  started = true;
  mode = next;
  for (const b of document.querySelectorAll('.tabs button')) b.setAttribute('aria-selected', b.dataset.mode === mode);
  $('visualbox').hidden = mode !== 'visual';
  $('code').hidden = mode === 'visual';
  if (mode === 'visual') {
    if (!editor) {
      editor = window.HvmEditor($('visual'), htmlText);
      editor.on('update', schedulePreview);
    } else {
      editor.commands.setContent(htmlText);
    }
  } else {
    $('code').value = mode === 'html' ? htmlText : mdText;
  }
  schedulePreview();
}

const TOOLS = [
  ['Bold', (c) => c.toggleBold()], ['Italic', (c) => c.toggleItalic()],
  ['Heading', (c) => c.toggleHeading({level: 2})], ['Subheading', (c) => c.toggleHeading({level: 3})],
  ['List', (c) => c.toggleBulletList()], ['Numbered list', (c) => c.toggleOrderedList()],
  ['Link', (c) => {
    const url = window.prompt('Link address (leave empty to remove the link)');
    return url ? c.setLink({href: url}) : c.unsetLink();
  }],
  ['Image', (c) => {
    const src = window.prompt('Image address');
    return src ? c.setImage({src}) : c;
  }],
  ['Undo', (c) => c.undo()], ['Redo', (c) => c.redo()],
];
for (const [label, run] of TOOLS) {
  const b = document.createElement('button');
  b.type = 'button';
  b.textContent = label;
  b.onclick = () => { if (editor) run(editor.chain().focus()).run(); };
  $('tools').append(b);
}

function introMode() {
  return radio('intro') === 'network' ? 'network' : mode;
}

function schedulePreview() {
  clearTimeout(previewTimer);
  previewTimer = setTimeout(async () => {
    if ($('ownbox').hidden) return;
    try {
      const r = await api('preview', {intro_mode: mode, intro_src: currentText() || ' ', label: $('label').value});
      $('preview').srcdoc = '<!doctype html><meta charset="utf-8"><style>body{font:15px/1.6 system-ui,sans-serif;'
        + 'margin:12px;color:#1f2a16}img{max-width:100%;height:auto}h1{font-size:26px}</style>' + r.html;
    } catch (e) {
      $('preview').srcdoc = '';
    }
  }, 400);
}

for (const b of document.querySelectorAll('.tabs button')) b.onclick = () => setMode(b.dataset.mode);
$('code').addEventListener('input', schedulePreview);
$('startnet').onclick = () => {
  const start = '{{network_intro}}\n';
  if (mode === 'visual') editor.commands.setContent('<p>{{network_intro}}</p>');
  else $('code').value = start + $('code').value;
  schedulePreview();
};
$('xda_url').addEventListener('input', () => {
  const m = /xdaforums\.com\/m\/([^/]+)\.\d+/i.exec($('xda_url').value);
  if (m && !$('xda_name').dataset.typed) $('xda_name').value = decodeURIComponent(m[1]);
});
$('xda_name').addEventListener('input', () => { $('xda_name').dataset.typed = '1'; });

async function api(path, body) {
  const opts = body === undefined ? {} : {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body),
  };
  const r = await fetch('/_setup/api/' + path, opts);
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || 'HTTP ' + r.status);
  return data;
}

function radio(name) {
  return document.querySelector(`input[name=${name}]:checked`).value;
}

// How many of the most popular source files fit in the size cap (the website always comes first)
function capFiles(capBytes) {
  let left = capBytes - (info.size_website || 0), n = 0;
  for (const s of info.popular_sizes || []) {
    if (s > left) break;
    left -= s;
    n++;
  }
  return n;
}

function refreshChoice() {
  const what = radio('what');
  $('capbox').hidden = what !== 'popular' && what !== 'auto';
  $('fastbox').hidden = what === 'website';
  $('fastspace').hidden = !$('fast').checked || what === 'everything';
  const cap = +$('cap').value * GB;
  $('capgb').textContent = $('cap').value;
  $('capfiles').textContent = what === 'auto'
    ? `About ${Math.min(100, Math.round(cap / (info.size_everything || cap) * 100))}% of the whole archive, picked by what's missing near you`
    : `${capFiles(cap)} of ${(info.popular_sizes || []).length} source files, most popular phones first`;
  const size = what === 'everything' ? info.size_everything : what === 'website' ? info.size_website : cap;
  $('toobig').hidden = !(size > driveFree(chosenDrive()));
  $('disk').textContent = `Free space on the chosen drive: ${gb(driveFree(chosenDrive()))}.`;
  const capMax = Math.max(5, Math.min(+$('cap').dataset.max, Math.floor(driveFree(chosenDrive()) / GB / 5) * 5));
  $('cap').max = capMax;
  if (+$('cap').value > capMax) $('cap').value = capMax;
  $('pubbox').hidden = radio('public') !== 'yes';
  $('proxybox').hidden = radio('proxy') !== 'proxy';
  $('freebox').hidden = radio('proxy') !== 'free';
  $('domainbox').hidden = radio('proxy') === 'free';
  $('tunnelbox').hidden = radio('proxy') !== 'tunnel';
  $('tunnelurl').textContent = `localhost:${info.tunnel_port}`;
  $('tunnelsaved').hidden = !info.has_tunnel_token;
  $('proxyhint').textContent = `Point https://${$('domain').value.trim().toLowerCase() || 'your domain'} at `
    + `http://${location.hostname}:${$('proxy_port').value.trim() || '8460'} in your proxy. If the proxy is on another `
    + 'machine, let it through this box\'s firewall too.';
  const own = radio('intro') === 'own';
  if (own && $('ownbox').hidden) {
    $('ownbox').hidden = false;
    setMode(mode);
  }
  $('ownbox').hidden = !own;
}

// ---- one question per page ----
let step = 0;
const FREE = /^[a-z0-9](?:[a-z0-9-]{1,28}[a-z0-9])$/;
const nameState = {};      // name -> true (free) / false (taken) / null (couldn't check), from the network
let nameTimer = 0;
function watchName(input, hint) {
  input.addEventListener('input', () => {
    const n = input.value.trim().toLowerCase();
    clearTimeout(nameTimer);
    if (!n) { hint.textContent = ''; return; }
    if (!FREE.test(n)) { hint.textContent = '3 to 30 letters, digits or dashes'; return; }
    hint.textContent = `hvm-${n}.toaster.quest: checking...`;
    nameTimer = setTimeout(async () => {
      const r = await api('name', {name: n}).catch(() => ({available: null}));
      nameState[n] = r.available;
      if (input.value.trim().toLowerCase() === n) {
        hint.textContent = `hvm-${n}.toaster.quest: ` + (r.available ? 'free' : r.available === false ? 'taken, pick another' : "couldn't check; it's checked again when you join");
      }
    }, 400);
  });
}
const HOST = /^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/;
const SAFE = /^[^|\r\n<>{}\[\]]*$/;

function steps() {
  return [...document.querySelectorAll('.step')];
}

function showStep(n) {
  const list = steps();
  step = Math.max(0, Math.min(n, list.length - 1));
  for (const el of document.querySelectorAll('.step')) el.hidden = el !== list[step];
  $('stepno').textContent = `Step ${step + 1} of ${list.length}`;
  $('back').hidden = step === 0 && !!(info.setup || {}).what;   // first page: Back returns to the one-click start
  $('go').textContent = step === list.length - 1 ? 'Start' : 'Next';
  $('go').disabled = step === list.length - 1 && !drives.length;
  $('err').textContent = '';
  if (list[step].dataset.step === 'review') fillReview();
  window.scrollTo(0, 0);
}

// Problems the server would also refuse, caught on the page they belong to
function stepError(name) {
  if (name === 'public' && radio('public') === 'yes') {
    if (radio('proxy') === 'free') {
      const n = $('free_name').value.trim().toLowerCase();
      if (!FREE.test(n)) return 'Pick a name for your free address: 3 to 30 letters, digits or dashes.';
      if (nameState[n] === false) return `hvm-${n}.toaster.quest is taken; pick another name.`;
    } else if (!HOST.test($('domain').value.trim().toLowerCase())) return 'Enter the domain name this mirror will be reachable at, like mirror.example.com.';
    const l = $('label').value.trim();
    if (l.length < 2 || !SAFE.test(l)) return 'Give the mirror a name of 2 to 40 characters, without | < > { } [ ].';
    if (!SAFE.test($('description').value)) return 'Leave | < > { } [ ] out of the description.';
    if (radio('proxy') === 'tunnel' && !info.has_tunnel_token && !$('tunnel_token').value.trim()) return "Paste your Cloudflare Tunnel's token.";
    if (radio('proxy') === 'proxy') {
      const port = +$('proxy_port').value.trim();
      if (!(port >= 1024 && port <= 65535) || [info.lan_port, 8451, 8459].includes(port)) return `Pick a port between 1024 and 65535, other than ${info.lan_port}, 8451 and 8459 (this mirror uses those).`;
    }
  }
  if (name === 'public' && radio('public') === 'yes' && $('xda_url').value.trim()) {
    if (!/^https:\/\/(www\.)?xdaforums\.com\/m\/[a-z0-9_.-]+\.\d+\/?$/i.test($('xda_url').value.trim())) return 'That XDA link should look like https://xdaforums.com/m/yourname.12345/';
    if ($('xda_name').value.trim().length < 2) return 'Enter your XDA username exactly as XDA shows it.';
  }
  if (name === 'intro' && radio('intro') === 'own' && !currentText().replace(/<[^>]*>/g, '').trim()) return "The page is empty. Write something, or use the network's page.";
  return '';
}

function fillReview() {
  const what = radio('what');
  const rows = [
    ['Keep', what === 'everything' ? 'Everything' : what === 'website' ? 'The website and bootloader tools'
      : what === 'auto' ? `Auto: what helps the network most, up to ${$('cap').value} GB` : `The most popular phones, up to ${$('cap').value} GB`],
    ['Keep files on', driveText(chosenDrive())],
    ['Fast mode copies', !$('fast').checked || what === 'website' ? 'Off' : what === 'everything' || radio('fast_space') === 'extra' ? 'On, on top of that' : 'On, counted in that size'],
    ['Public', radio('public') === 'yes' ? `Yes: ${$('label').value.trim()} at https://${radio('proxy') === 'free' ? `hvm-${$('free_name').value.trim().toLowerCase()}.toaster.quest (once accepted)` : $('domain').value.trim().toLowerCase()}`
      + ({proxy: `, through your reverse proxy to port ${$('proxy_port').value.trim()}`, tunnel: ', through a Cloudflare Tunnel', direct: ''}[radio('proxy')]) : 'No, just this network'],
  ];
  if (radio('public') === 'yes') rows.push(['XDA', $('xda_url').value.trim() ? `${$('xda_name').value.trim()} (code ${info.xda_code})` : 'None']);
  rows.push(['Front page', radio('intro') === 'network' ? "The network's page" : `My own (${{visual: 'Visual', html: 'HTML', markdown: 'Markdown'}[mode]})`]);
  rows.push(['Download from', $('source').selectedOptions[0].textContent]);
  $('review').replaceChildren(...rows.flatMap(([k, v]) => {
    const dt = document.createElement('dt'), dd = document.createElement('dd');
    dt.textContent = k;
    dd.textContent = v;
    return [dt, dd];
  }));
}

$('back').onclick = () => step === 0 && !(info.setup || {}).what ? showQuick() : showStep(step - 1);

// ---- one-click start with recommended settings ----
function recommended() {
  const half = (drives.length ? mostFree().free_gb : 0) * GB / 2;
  if (info.size_everything && info.size_everything <= half) return {what: 'everything', label: `Everything (${gb(info.size_everything)})`};
  const cap = Math.max(5, Math.floor(half / GB / 5) * 5);
  return {what: 'auto', cap_gb: cap, label: `Up to ${cap} GB (half your free space): the website, plus the files no mirror near you has yet. It swaps them over time as the network changes.`};
}

function showQuick() {
  $('status').hidden = true;
  $('setup').hidden = true;
  $('quick').hidden = false;
  const r = recommended();
  $('quickgo').disabled = !drives.length;
  $('qerr').textContent = drives.length ? '' : NO_DRIVES;
  const rows = [['Keep', r.label], ['Keep files on', driveText(mostFree())], ['Download from', htcOpen ? 'HTC while its site is up, then the fastest mirror' : 'The fastest mirror (speed test)'], ['Front page', "The network's page"]];
  $('quicklist').replaceChildren(...rows.flatMap(([k, v]) => {
    const dt = document.createElement('dt'), dd = document.createElement('dd');
    dt.textContent = k;
    dd.textContent = v;
    return [dt, dd];
  }));
}

watchName($('free_name'), $('freehint'));
watchName($('qfree'), $('qfreehint'));
$('qpublic').addEventListener('change', () => { $('qpubbox').hidden = !$('qpublic').checked; });
$('custom').onclick = () => { $('quick').hidden = true; showSetup(); };
$('quickgo').onclick = async () => {
  if (!drives.length) return;
  $('quickgo').disabled = true;
  const r = recommended();
  const pub = $('qpublic').checked;
  if (pub) {        // same checks as the public page of the wizard
    $('free_name').value = $('qfree').value;
    $('label').value = $('qlabel').value;
    document.querySelector('input[name=public][value=yes]').checked = true;
    document.querySelector('input[name=proxy][value=free]').checked = true;
    const problem = stepError('public');
    if (problem) { $('qerr').textContent = problem; $('quickgo').disabled = false; return; }
  }
  try {
    await api('start', {storage: storageValue(mostFree()), what: r.what, cap_gb: r.cap_gb || 50, source: 'auto', public: pub, reach: 'free',
      free_name: $('qfree').value.trim().toLowerCase(), label: $('qlabel').value, intro_mode: 'network', intro_src: ''});
    $('quick').hidden = true;
    showStatus();
  } catch (e) {
    $('qerr').textContent = e.message;
  }
  $('quickgo').disabled = false;
};

function showSetup() {
  $('status').hidden = true;
  $('setup').hidden = false;
  $('s-everything').textContent = info.size_everything ? `${gb(info.size_everything)}: every source file and the whole website` : '';
  $('s-website').textContent = info.size_website ? gb(info.size_website) : '';
  const max = Math.max(5, Math.floor((info.size_everything || 500 * GB) / GB / 5) * 5);
  $('cap').dataset.max = max;
  const s0 = info.setup || {};
  fillDrives(s0.what ? drives.find((d) => d.current) : null);
  $('cap').max = max;
  $('cap').value = Math.min(100, max, Math.max(5, Math.floor(driveFree(chosenDrive()) / GB / 5) * 5 - 5));
  const sel = $('source');
  $('htc-note').hidden = !htcOpen;
  sel.length = 1;
  for (const m of info.mirrors) sel.add(new Option(m.label, m.origin));
  const s = info.setup || {};
  if (s.what) document.querySelector(`input[name=what][value=${s.what}]`).checked = true;
  if (s.cap_gb) $('cap').value = s.cap_gb;
  $('fast').checked = !!s.fast;
  if (s.fast_space) document.querySelector(`input[name=fast_space][value=${s.fast_space}]`).checked = true;
  if (s.source) sel.value = s.source;
  $('xdacode').textContent = info.xda_code;
  if (s.intro_mode && s.intro_mode !== 'network') {
    if (s.intro_mode === 'markdown') mdText = s.intro_src; else htmlText = s.intro_src;
    mode = s.intro_mode;
    document.querySelector('input[name=intro][value=own]').checked = true;
  }
  if (s.xda_url) {
    $('xda_url').value = s.xda_url;
    $('xda_name').value = s.xda_name || '';
    $('xda_name').dataset.typed = '1';
  }
  if (s.public) {
    document.querySelector('input[name=public][value=yes]').checked = true;
    $('domain').value = s.domain || '';
    $('label').value = s.label || '';
    $('description').value = s.description || '';
    if (s.reach) document.querySelector(`input[name=proxy][value=${s.reach}]`).checked = true;
    if (s.free_name) $('free_name').value = s.free_name;
    if (s.proxy_port) $('proxy_port').value = s.proxy_port;
  }
  refreshChoice();
  showStep(0);
}

document.addEventListener('change', refreshChoice);
$('cap').addEventListener('input', refreshChoice);

$('test').onclick = async () => {
  $('test').disabled = true;
  $('test').textContent = 'Testing...';
  try {
    const rows = await api('speedtest', {});
    const t = $('speeds');
    t.replaceChildren(...rows.map((r) => {
      const tr = document.createElement('tr');
      for (const v of [r.label, r.mbps ? r.mbps + ' Mbit/s' : 'not reachable']) {
        const td = document.createElement('td');
        td.textContent = v;
        tr.append(td);
      }
      return tr;
    }));
    t.hidden = false;
  } catch (e) {
    $('err').textContent = e.message;
  }
  $('test').disabled = false;
  $('test').textContent = 'Test the speeds again';
};

$('setup').onsubmit = async (ev) => {
  ev.preventDefault();
  $('err').textContent = '';
  const list = steps();
  if (step < list.length - 1) {
    const problem = stepError(list[step].dataset.step);
    if (problem) $('err').textContent = problem; else showStep(step + 1);
    return;
  }
  $('go').disabled = true;
  try {
    await api('start', {
      storage: storageValue(chosenDrive()), what: radio('what'), cap_gb: +$('cap').value, source: $('source').value,
      fast: $('fast').checked && radio('what') !== 'website', fast_space: radio('fast_space'),
      public: radio('public') === 'yes', domain: $('domain').value, label: $('label').value,
      description: $('description').value, reach: radio('proxy'), free_name: $('free_name').value.trim().toLowerCase(), proxy_port: radio('proxy') === 'proxy' ? $('proxy_port').value.trim() : '',
      tunnel_token: radio('proxy') === 'tunnel' ? $('tunnel_token').value.trim() : '', xda_url: $('xda_url').value, xda_name: $('xda_name').value,
      intro_mode: introMode(), intro_src: introMode() === 'network' ? '' : currentText(),
    });
    showStatus();
  } catch (e) {
    $('err').textContent = e.message;
  }
  $('go').disabled = !drives.length;
};

$('reopen').onclick = async () => {
  await api('reopen', {});
  info = await api('info');
  drives = await api('drives');
  showSetup();
};

const JOIN = {
  none: 'No', pending: 'Waiting for the network owner to accept it', accepted: 'Yes: listed on every mirror',
  denied: 'The network owner declined it', error: "Couldn't send the request yet; it will try again",
};

async function poll() {
  if ($('status').hidden) return;
  try {
    const s = await api('status');
    $('phase').textContent = s.phase ? s.phase[0].toUpperCase() + s.phase.slice(1) : '';
    const pct = s.bytes_total ? Math.min(100, (s.bytes_done || 0) / s.bytes_total * 100) : 0;
    $('pbar').style.width = pct.toFixed(1) + '%';
    $('files').textContent = s.files_total ? `${s.files_done} of ${s.files_total}` : '';
    $('bytes').textContent = s.bytes_total ? `${gb(s.bytes_done || 0)} of ${gb(s.bytes_total)}` : '';
    $('speed').textContent = s.speed_bps && s.phase === 'downloading' ? (s.speed_bps * 8 / 1e6).toFixed(1) + ' Mbit/s' : '';
    const left = s.bytes_total - (s.bytes_done || 0);
    const eta = s.speed_bps && left > 0 && s.phase === 'downloading' ? left / s.speed_bps : 0;
    $('eta').textContent = eta ? (eta > 5400 ? (eta / 3600).toFixed(1) + ' hours' : Math.ceil(eta / 60) + ' minutes') : '';
    $('current').textContent = s.current || '';
    const j = s.join || {};
    $('join').textContent = (info.setup && info.setup.public ? JOIN[j.status] || j.status : 'No') + (j.message ? ` (${j.message})` : '');
    $('serr').textContent = s.error || '';
    $('tunnel-dt').hidden = $('tunnel').hidden = !s.tunnel;
    $('tunnel').textContent = s.tunnel || '';
  } catch (e) {
    $('serr').textContent = e.message;
  }
}

function showStatus() {
  $('setup').hidden = true;
  $('status').hidden = false;
  api('info').then((i) => { info = i; poll(); });
}

(async () => {
  try {
    info = await api('info');
    drives = await api('drives');
  } catch (e) {
    $('loading').textContent = e.message;
    return;
  }
  $('loading').hidden = true;
  if (info.setup && info.setup.done) showStatus(); else if (info.setup && info.setup.what) showSetup(); else showQuick();
  setInterval(poll, 3000);
})();

// An old complaint goes away as soon as something is changed
document.addEventListener('input', () => { $('err').textContent = ''; });
