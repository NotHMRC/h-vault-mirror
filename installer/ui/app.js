const { invoke } = window.__TAURI__.core;
const { listen } = window.__TAURI__.event;
const { openUrl } = window.__TAURI__.opener;
const $ = (id) => document.getElementById(id);
let checked = null;   // {host, fingerprint} once the user has seen the fingerprint
let setupUrl = '';
const extra = [];   // networks with public addresses the user said are their home network

function esc(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
}

async function scan() {
  $('rescan').disabled = true;
  $('scanstate').textContent = 'Looking for computers on your network...';
  $('hosts').innerHTML = '';
  try {
    const { hosts, skipped } = await invoke('scan', { extra: extra.map((n) => n.replace(/\.x$/, '')) });
    $('scanstate').textContent = hosts.length ? `Found ${hosts.length}.` : 'None found. Type its address below instead.';
    $('skipped').innerHTML = '';
    for (const n of skipped) {
      // Unusual for a home network: only look there if the user says so
      const p = document.createElement('p');
      p.className = 'hint';
      p.textContent = `This computer is also on ${n}, which uses public internet addresses, so it didn't look there. `;
      const b = document.createElement('button');
      b.className = 'ghost';
      b.textContent = `That's my home network: look on ${n}`;
      b.onclick = () => { extra.push(n); scan(); };
      p.append(b);
      $('skipped').append(p);
    }
    for (const h of hosts) {
      const d = document.createElement('div');
      d.className = 'host';
      d.dataset.ip = h.ip;
      d.innerHTML = `<div><b>${esc(h.name || h.ip)}</b>${h.mirror ? '<span class="tag">a mirror may already be here</span>' : ''}
        <small>${esc([h.name ? h.ip : '', h.kind, h.banner].filter(Boolean).join(' · '))}</small></div>`;
      d.onclick = () => {
        document.querySelectorAll('.host').forEach((x) => x.classList.toggle('sel', x === d));
        $('host').value = h.ip;
        resetKey();
        $('user').focus();
      };
      $('hosts').append(d);
    }
  } catch (e) {
    $('scanstate').textContent = `Couldn't look: ${e}`;
  }
  $('rescan').disabled = false;
}

function resetKey() {
  checked = null;
  $('keybox').hidden = true;
  $('go').lastChild.textContent = 'Install';
  $('err').textContent = '';
}

async function go() {
  const host = $('host').value.trim();
  const user = $('user').value.trim();
  $('err').textContent = '';
  if (!host) return ($('err').textContent = 'Pick a computer, or type its address.');
  if (!user) return ($('err').textContent = 'Type the username you log in to it with.');
  $('go').disabled = true;
  try {
    if (!checked || checked.host !== host) {
      // First click: show who we're talking to before sending the password
      const k = await invoke('host_key', { host });
      $('fp').textContent = k.fingerprint;
      $('keybox').hidden = false;
      if (k.status === 'changed') {
        $('fpnote').innerHTML = '<span class="bad">This does not match what this computer saw from that address before. ' +
          'Something else may be pretending to be it, so the installer stopped. If you reinstalled that computer, remove ' +
          'its old entry from your known_hosts file and try again.</span>';
        return;
      }
      checked = { host, fingerprint: k.fingerprint };
      if (k.status === 'new') {
        $('fpnote').innerHTML = 'First time connecting to it from here. If you want to be sure, run ' +
          '<span class="code">ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub</span> on it and compare.';
        $('go').lastChild.textContent = 'That\'s it: install';
        return;
      }
      $('fpnote').innerHTML = '<span class="good">Matches what this computer saw from it before.</span>';
    }
    await run(host, user);
  } catch (e) {
    $('err').textContent = String(e);
  } finally {
    $('go').disabled = false;
  }
}

async function run(host, user) {
  $('s-pick').hidden = $('s-login').hidden = true;
  $('s-run').hidden = false;
  $('done').hidden = $('back').hidden = true;
  $('runtitle').textContent = '3. Installing';
  $('log').textContent = '';
  let steps = 0;
  const unlisten = await listen('log', (ev) => {
    const line = ev.payload.replace(/\x1b\[[0-9;]*m/g, '');
    if (line.startsWith('==>')) $('barfill').style.width = `${Math.min(95, 8 + ++steps * 12)}%`;
    $('log').textContent += line + '\n';
    $('log').scrollTop = $('log').scrollHeight;
  });
  try {
    setupUrl = await invoke('install', { host, user, password: $('password').value, fingerprint: checked.fingerprint });
    $('barfill').style.width = '100%';
    $('runtitle').textContent = '3. Done';
    $('link').textContent = setupUrl;
    $('done').hidden = false;
  } catch (e) {
    $('runtitle').textContent = '3. Something went wrong';
    $('log').textContent += `\n${e}\n`;
    $('log').scrollTop = $('log').scrollHeight;
    $('back').hidden = false;
  } finally {
    unlisten();
    $('password').value = '';
  }
}

$('rescan').onclick = scan;
$('go').onclick = go;
$('host').oninput = resetKey;
$('open').onclick = () => openUrl(setupUrl);
$('back').onclick = () => {
  $('s-run').hidden = true;
  $('s-pick').hidden = $('s-login').hidden = false;
  resetKey();
};
scan();
