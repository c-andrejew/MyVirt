// MyVirt console – connects noVNC to /api/vms/<uuid>/vnc (of this or of a linked server)
const params = new URLSearchParams(location.search);
const uuid = params.get('vm'), node = params.get('node') || '';
const base = `/api/${node ? `nodes/${encodeURIComponent(node)}/p/` : ''}vms/${encodeURIComponent(uuid || '')}`;
const $ = s => document.querySelector(s);
const overlay = $('#overlay'), ovMsg = $('#ov-msg'), ovActions = $('#ov-actions');

let theme = null;
try { theme = localStorage.getItem('myvirt-theme'); } catch (e) { /* ignore */ }
document.documentElement.dataset.theme = theme || 'dark';

const KS = {
  ctrl: [0xffe3, 'ControlLeft'], alt: [0xffe9, 'AltLeft'], shift: [0xffe1, 'ShiftLeft'], super: [0xffeb, 'MetaLeft'],
  del: [0xffff, 'Delete'], backspace: [0xff08, 'Backspace'], tab: [0xff09, 'Tab'], esc: [0xff1b, 'Escape'],
  enter: [0xff0d, 'Enter'], printscreen: [0xff61, 'PrintScreen'],
  f1: [0xffbe, 'F1'], f2: [0xffbf, 'F2'], f4: [0xffc1, 'F4'], f7: [0xffc4, 'F7'],
};

let RFB = null, rfb = null, vm = null, scaleFit = true, retryTimer = null, wantConnected = true;

async function api(method, path) {
  const r = await fetch(path, { method, headers: { 'X-MyVirt': '1' }, credentials: 'same-origin' });
  if (r.status === 401) { location.href = '/'; throw new Error('not logged in'); }
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.detail || r.statusText);
  return d;
}

function show(msg, actions = []) {
  ovMsg.textContent = msg;
  ovActions.innerHTML = '';
  actions.forEach(([label, fn, cls]) => {
    const b = document.createElement('button');
    b.textContent = label; if (cls) b.className = cls; b.onclick = fn;
    ovActions.appendChild(b);
  });
  overlay.hidden = false;
}

async function refreshVM() {
  try {
    vm = await api('GET', base);
    $('#vm-name').textContent = vm.name;
    document.title = `${vm.name} – Console`;
    $('#st-dot').className = 'dot ' + vm.state;
    $('#b-power').hidden = vm.state !== 'stopped' && vm.state !== 'crashed';
  } catch (e) { show('Error: ' + e.message); }
  return vm;
}

async function startVM() {
  try { await api('POST', `${base}/power/start`); show('Starting VM…'); setTimeout(connect, 1500); }
  catch (e) { show('Could not start: ' + e.message, [['Retry', startVM]]); }
}

function scheduleRetry() {
  clearTimeout(retryTimer);
  retryTimer = setTimeout(connect, 3000);
}

async function connect() {
  clearTimeout(retryTimer);
  if (!RFB) return;
  if (rfb) { try { rfb.disconnect(); } catch (e) { /* ignore */ } rfb = null; }
  await refreshVM();
  if (!vm) return;
  if (vm.state !== 'running' && vm.state !== 'paused') {
    show(`The VM is ${vm.state}.`, [['▶ Start VM', startVM, 'primary'], ['Check again', connect]]);
    scheduleRetry();
    return;
  }
  show('Connecting…');
  const url = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}${base}/vnc`;
  rfb = new RFB($('#screen'), url, { wsProtocols: ['binary'] });
  rfb.scaleViewport = scaleFit;
  rfb.clipViewport = !scaleFit;
  rfb.resizeSession = false;
  rfb.focusOnClick = true;
  rfb.background = '#000';
  rfb.addEventListener('connect', () => { overlay.hidden = true; rfb.focus(); });
  rfb.addEventListener('disconnect', () => {
    rfb = null;
    if (!wantConnected) return;
    show('Disconnected. Reconnecting…', [['Reconnect now', connect]]);
    scheduleRetry();
  });
  rfb.addEventListener('securityfailure', e => show('Security failure: ' + (e.detail.reason || '')));
}

function sendCombo(names) {
  if (!rfb) return;
  const keys = names.map(n => KS[n]);
  keys.forEach(([ks, code]) => rfb.sendKey(ks, code, true));
  keys.slice().reverse().forEach(([ks, code]) => rfb.sendKey(ks, code, false));
  rfb.focus();
}

const SHIFTED = '~!@#$%^&*()_+{}|:"<>?';
function typeText(text, enter) {
  if (!rfb) return;
  for (const ch of text) {
    if (ch === '\n') { rfb.sendKey(KS.enter[0], KS.enter[1]); continue; }
    if (ch === '\t') { rfb.sendKey(KS.tab[0], KS.tab[1]); continue; }
    const cp = ch.codePointAt(0);
    const keysym = cp < 0x100 ? cp : (0x01000000 | cp);
    const shift = (ch >= 'A' && ch <= 'Z') || SHIFTED.includes(ch);
    if (shift) rfb.sendKey(KS.shift[0], KS.shift[1], true);
    rfb.sendKey(keysym, null);
    if (shift) rfb.sendKey(KS.shift[0], KS.shift[1], false);
  }
  if (enter) rfb.sendKey(KS.enter[0], KS.enter[1]);
  rfb.focus();
}

// ---------------------------------------------------------------- toolbar
$('#b-cad').onclick = () => { if (rfb) { rfb.sendCtrlAltDel(); rfb.focus(); } };
$('#b-keys').onclick = e => { e.stopPropagation(); $('#keys').hidden = !$('#keys').hidden; };
document.addEventListener('click', () => { $('#keys').hidden = true; });
$('#keys').onclick = e => { const b = e.target.closest('[data-combo]'); if (b) sendCombo(b.dataset.combo.split(',')); };
$('#b-type').onclick = () => { const t = $('#typebox'); t.hidden = !t.hidden; if (!t.hidden) $('#type-text').focus(); };
$('#type-cancel').onclick = () => { $('#typebox').hidden = true; };
$('#type-send').onclick = () => {
  typeText($('#type-text').value, $('#type-enter').checked);
  $('#type-text').value = '';
  $('#typebox').hidden = true;
};
$('#b-scale').onclick = () => {
  scaleFit = !scaleFit;
  $('#b-scale').querySelector('.lbl').textContent = scaleFit ? 'Scale: fit' : 'Scale: 1:1';
  if (rfb) { rfb.scaleViewport = scaleFit; rfb.clipViewport = !scaleFit; }
};
$('#b-full').onclick = () => {
  if (document.fullscreenElement) document.exitFullscreen();
  else document.documentElement.requestFullscreen().catch(() => {});
};
$('#b-reconnect').onclick = connect;
$('#b-power').onclick = startVM;
window.addEventListener('beforeunload', () => { wantConnected = false; if (rfb) rfb.disconnect(); });

// ---------------------------------------------------------------- start
(async () => {
  if (!uuid) { show('No VM given.'); return; }
  try {
    RFB = (await import('/novnc/core/rfb.js')).default;
  } catch (e) {
    show('noVNC is not installed on the server (/opt/myvirt/novnc). Re-run install.sh.');
    return;
  }
  connect();
})();
