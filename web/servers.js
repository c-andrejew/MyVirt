'use strict';
/* MyVirt web UI – linked MyVirt servers. */

const PATH_LABEL = { home: 'home network', wireguard: 'WireGuard', other: 'other address' };
const CONNECT_LABEL = { off: 'not connected', home: 'home network', wireguard: 'WireGuard tunnel' };
const groupFp = fp => fp.replace(/(.{24})(?=.)/g, '$1​');  // lets a long fingerprint wrap

async function linkDialog() {
  const p = await formModal({
    title: 'Link a server', okLabel: 'Next',
    intro: 'The other server needs MyVirt 2.0 or newer and has to be reachable from this one – in your home network or through a WireGuard connection.',
    fields: [{ name: 'address', label: 'Address of the other MyVirt', value: '', full: true, placeholder: '192.168.1.20', hint: 'As in the browser, e.g. 192.168.1.20 or https://server:8006' }],
    onSubmit: async v => ({ ...(await POST('/api/nodes/probe', { address: v.address.trim() })), address: v.address.trim() }),
  });
  if (!p) return null;
  const r = await formModal({
    title: `Link ${p.host}`, wide: true, okLabel: 'Link server',
    fields: [
      { type: 'info', cls: p.trusted ? 'notice small' : 'notice warn small', html: p.trusted ? 'The certificate of this server is confirmed by a public certificate authority.'
        : html`Make sure you are talking to the right server: open MyVirt <b>on the other server</b>, go to <b>Linked servers</b> and compare the fingerprint shown there.<div class="mono" style="margin-top:6px;overflow-wrap:anywhere">${groupFp(p.fingerprint)}</div>` },
      ...(p.trusted ? [] : [{ name: 'same', label: 'The fingerprint is the same', type: 'checkbox', value: false, full: true }]),
      { name: 'username', label: 'MyVirt user on the other server', value: 'admin' },
      { name: 'password', label: 'Password', type: 'password', value: '' },
      { type: 'info', html: 'The password is used once and not stored. Afterwards both servers recognise each other by a key that you can revoke at any time by removing the link.' },
      { name: 'mutual', label: 'Both ways: this server can also be managed from there', type: 'checkbox', value: true, full: true },
    ],
    onSubmit: v => {
      if (!p.trusted && !v.same) throw new Error('Compare the fingerprint first and tick the box');
      return POST('/api/nodes', { address: p.address, fingerprint: p.fingerprint, username: v.username, password: v.password, mutual: v.mutual });
    },
  });
  if (r) toast('Server linked', 'ok');
  return r;
}

async function pathDialog(n) {
  const paths = await GET(`/api/nodes/${n.id}/paths`);
  return formModal({
    title: `Path to ${n.name}`, wide: true,
    intro: 'Which address this server uses to manage the other one and to move machines. The connection is encrypted on every path.',
    fields: [
      { name: 'host', label: 'Path', type: 'select', value: n.host, full: true, options: paths.map(p => ({ value: p.ip, disabled: !p.reachable && !p.current,
        label: `${p.ip} – ${PATH_LABEL[p.kind] || p.kind}${p.iface ? ` (${p.iface})` : ''}, ${p.reachable ? `${Math.max(1, Math.round(p.latency * 1000))} ms` : 'not reachable'}` })) },
      { type: 'info', html: 'To use WireGuard here, both servers must be in the same WireGuard network (Network → Host WireGuard).' },
    ],
    onSubmit: v => PUT(`/api/nodes/${n.id}`, { host: v.host }).then(r => { toast('Saved', 'ok'); return r; }),
  });
}

async function connectDialog(n) {
  const shared = (S.self || {}).shared || [];
  return formModal({
    title: `Machines here ↔ machines on ${n.name}`, wide: true,
    intro: 'Decides whether virtual machines and containers on the two servers can talk to each other, and which way they take. Only networks marked as "Reachable from linked servers" take part. The setting applies to both servers.',
    fields: [
      { name: 'vms', label: 'Connection', type: 'select', value: n.vms, full: true, options: [
        { value: 'off', label: 'Not connected' },
        { value: 'home', label: 'Through the home network – fastest, not encrypted on the way' },
        { value: 'wireguard', label: 'Through a WireGuard tunnel between the two servers – encrypted, also works over the internet' }] },
      { type: 'info', html: html`<dl class="kv"><dt>Shared here</dt><dd class="mono">${shared.join(', ') || 'nothing yet'}</dd><dt>Shared on ${n.name}</dt><dd class="mono">${n.shared.join(', ') || 'nothing yet'}</dd></dl>` },
      { name: 'x', type: 'info', show: v => v.vms === 'wireguard', html: 'The tunnel uses UDP port 51821 and the same addresses as the management path. Only this traffic goes through it; the internet access of servers and machines does not change.' },
    ],
    onSubmit: v => PUT(`/api/nodes/${n.id}`, { vms: v.vms }).then(r => { toast(v.vms === 'off' ? 'Networks disconnected' : 'Networks connected', 'ok'); return r; }),
  });
}

async function viewServers(main, alive) {
  let nodes = [];
  setHTML(main, html`<div class="page-head"><h1>Linked servers</h1><div class="actions"><button class="primary" data-act="link">${icon('link')} Link a server</button></div></div><div class="stack" id="srv"></div>`);
  function status(n) {
    if (!n.manage) return html`<span class="badge">manages this server</span>`;
    return n.online ? html`<span class="badge ok">online</span>` : n.online === false ? html`<span class="badge bad">offline</span>` : html`<span class="badge">checking…</span>`;
  }
  function tunnel(n) {
    if (n.vms !== 'wireguard') return '';
    const t = n.tunnel;
    if (!t || !t.handshake) return html` <span class="badge warn">waiting for the other side</span>`;
    return html` <span class="badge ${t.age < 200 ? 'ok' : 'warn'}">last contact ${fmtAgo(t.handshake)}</span> <span class="muted small">↓ ${fmtBytes(t.rx)} ↑ ${fmtBytes(t.tx)}</span>`;
  }
  async function load() {
    const [list, self] = await Promise.all([GET('/api/nodes'), GET('/api/nodes/self')]);
    if (!alive()) return;
    nodes = S.nodes = list; S.self = self;
    setHTML($('#srv'), html`
      ${list.length ? '' : html`<div class="notice info">Link your other MyVirt servers to see and control all machines from this page, to move or copy machines between servers, and to let their networks talk to each other. You log in to the other server once; after that your login here is enough.</div>`}
      ${list.map((n, i) => html`<div class="card"><div class="card-head"><h3>${icon('server')} ${n.name}</h3>${status(n)}
          ${n.manage ? html`<a class="btn sm" href="${link('#/', n.id)}">Open</a>` : ''}<button class="sm danger" data-act="unlink" data-i="${i}">Remove link</button></div>
        <div class="card-body stack">
          ${n.manage && n.online === false && n.error ? html`<div class="notice bad small">${n.error}</div>` : ''}
          ${n.conflicts.map(c => html`<div class="notice warn small">${c} – it is not connected until one of them has another subnet.</div>`)}
          <dl class="kv">
            <dt>Managed through</dt><dd>${n.manage ? html`<span class="mono">${n.host}</span> (${PATH_LABEL[n.path] || n.path})${n.latency ? html` <span class="muted small">${Math.max(1, Math.round(n.latency * 1000))} ms</span>` : ''} <button class="sm" data-act="path" data-i="${i}">Change</button>`
              : 'It can manage this server, but not the other way round. Link it here to change that.'}</dd>
            <dt>Machines on both servers</dt><dd>${CONNECT_LABEL[n.vms]}${tunnel(n)} ${n.manage ? html`<button class="sm" data-act="connect" data-i="${i}">Change</button>` : ''}</dd>
            ${n.vms !== 'off' ? html`<dt>Reachable networks there</dt><dd class="mono">${n.shared.join(', ') || html`<span class="muted">none are shared</span>`}</dd>` : ''}
            <dt>MyVirt version</dt><dd>${n.version || '–'}${n.version && n.version !== self.version ? html` <span class="badge warn">this server has ${self.version}</span>` : ''}</dd>
            <dt>Rights</dt><dd>${[n.manage && 'managed from here', n.managed_by && 'may manage this server'].filter(Boolean).join(', ')}</dd>
          </dl></div></div>`)}
      <div class="card"><div class="card-head"><h3>This server</h3></div><div class="card-body"><dl class="kv">
        <dt>Name</dt><dd>${self.name}</dd>
        <dt>Addresses</dt><dd>${self.addresses.map(a => html`<div><span class="mono">${a.ip}</span> <span class="muted small">${PATH_LABEL[a.kind] || a.kind} (${a.iface})</span></div>`)}</dd>
        <dt>Shared networks</dt><dd>${self.shared.length ? html`<span class="mono">${self.shared.join(', ')}</span>` : html`<span class="muted">none – mark a network under Network → Settings as reachable from linked servers</span>`}</dd>
        <dt>Certificate fingerprint</dt><dd class="mono small">${groupFp(self.fingerprint)}</dd><dt></dt><dd class="muted small">Compare the fingerprint when you link this server from another one.</dd></dl></div></div>`);
  }
  main.onclick = async e => {
    const a = e.target.closest('[data-act]');
    if (!a) return;
    const n = nodes[+a.dataset.i];
    let r = null;
    switch (a.dataset.act) {
      case 'link': r = await linkDialog(); break;
      case 'path': a.disabled = true; r = await pathDialog(n).catch(x => { toast(x.message, 'error'); }); a.disabled = false; break;
      case 'connect': r = await connectDialog(n); break;
      case 'unlink':
        if (await confirmDialog('Remove link', html`Remove the link with <b>${n.name}</b>? The servers can no longer manage each other and their networks are disconnected. Machines are not changed.`, { okLabel: 'Remove link', danger: true })) r = await run(() => DEL(`/api/nodes/${n.id}`), 'Link removed');
    }
    if (r) { await refreshVMs(true); if (alive()) load(); }
  };
  await load();
  every(6000, load);
}
