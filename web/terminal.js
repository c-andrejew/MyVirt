'use strict';
// MyVirt container terminal – connects xterm.js to /api/containers/<id>/terminal
(() => {
  const params = new URLSearchParams(location.search);
  const id = params.get('ct'), node = params.get('node') || '';
  const base = `/api/${node ? `nodes/${encodeURIComponent(node)}/p/` : ''}containers/${encodeURIComponent(id || '')}`;
  const $ = s => document.querySelector(s);
  const show = (msg, label, fn) => {
    $('#ov-msg').textContent = msg;
    $('#ov-btn').hidden = !label;
    $('#ov-btn').textContent = label || '';
    $('#ov-btn').onclick = fn || null;
    $('#overlay').hidden = false;
    if (label) $('#ov-btn').focus();
  };
  if (!id) return show('No container given.');
  if (!window.Terminal || !window.FitAddon) return show('The terminal (xterm.js) is not installed on the server. Run update.sh there.');

  const term = new Terminal({ cursorBlink: true, fontSize: 14, scrollback: 5000, fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace', theme: { background: '#000000' } });
  const fit = new FitAddon.FitAddon();
  term.loadAddon(fit);
  term.open($('#term'));
  fit.fit();
  let ws = null;
  const enc = new TextEncoder();
  const send = d => { if (ws && ws.readyState === 1) ws.send(d); };
  term.onData(d => send(enc.encode(d)));
  term.onBinary(d => send(Uint8Array.from(d, c => c.charCodeAt(0))));
  term.onResize(({ cols, rows }) => send(JSON.stringify({ cols, rows })));
  let timer = null;
  new ResizeObserver(() => { clearTimeout(timer); timer = setTimeout(() => fit.fit(), 80); }).observe($('#term'));

  async function connect() {
    show('Connecting…');
    try {
      const r = await fetch(base, { headers: { 'X-MyVirt': '1' }, credentials: 'same-origin' });
      if (r.status === 401 && !node) return show('You are not logged in any more.', 'Log in', () => { window.top.location.href = '/'; });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) return show(d.detail || r.statusText, 'Try again', connect);
      document.title = `${d.name} – Terminal`;
      if (d.state !== 'running') return show(`The container is ${d.state}.`, 'Check again', connect);
    } catch (e) { return show('Server not reachable', 'Try again', connect); }
    term.reset();
    const sock = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}${base}/terminal?cols=${term.cols}&rows=${term.rows}`);
    ws = sock;
    sock.binaryType = 'arraybuffer';
    sock.onopen = () => { $('#overlay').hidden = true; term.focus(); fit.fit(); };
    sock.onmessage = e => term.write(typeof e.data === 'string' ? e.data : new Uint8Array(e.data));
    sock.onclose = () => { if (ws === sock) { ws = null; show('The session ended.', 'Open a new one', connect); } };
  }
  window.addEventListener('beforeunload', () => { const s = ws; ws = null; if (s) s.close(); });
  connect();
})();
