'use strict';
/* MyVirt web UI – networks: virtual networks, port forwards, firewall, host bridges, WireGuard. */

// =====================================================================
// Network
// =====================================================================
// Host bridges are changed by a root helper with automatic rollback: after the
// change the browser must reach the server again and confirm, otherwise the
// old settings come back after ~2 minutes.
async function fetchJSON(method, path, body, ms = 4000, node = S.node) {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), ms);
  try {
    const opts = { method, headers: { 'X-MyVirt': '1' }, credentials: 'same-origin', signal: ctl.signal, cache: 'no-store' };
    if (body !== undefined) { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(body); }
    const r = await fetch(viaNode(path, node), opts);
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw Object.assign(new Error(d.detail || r.statusText), { status: r.status });
    return d;
  } finally { clearTimeout(timer); }
}

const HOSTNET_STEPS = {
  working: 'Applying the new network settings…',
  waiting_confirm: 'Applied. Checking that this browser can still reach the server…',
};

function hostnetProgress(nonce, title) {
  const node = S.node;
  return new Promise(resolve => {
    let box, closeFn, finished = false, confirmed = false, unreachableSince = null, dismissed = false;
    const started = Date.now();
    // Closing the dialog must not stop the confirmation – an unconfirmed change
    // would be rolled back – so polling continues and the result becomes a toast.
    modal({
      title, body: html`<div class="stack"><div id="hn-msg">Starting…</div><div class="progress"><span id="hn-bar" style="width:5%"></span></div>
        <div class="muted small" id="hn-hint">The connection to the server may drop for a few seconds. Keep this page open – if the server cannot be reached for 2 minutes, the previous network settings are restored automatically.</div></div>`,
      buttons: [],
      onMount: (form, m) => { box = form; closeFn = m.close; },
    }).then(() => {
      if (finished) return;
      dismissed = true;
      toast('The network change continues in the background – keep this tab open until it finishes.', 'info', 8000);
      resolve(null);
    });
    const show = (msg, pct, hint) => {
      if (!box) return;
      $('#hn-msg', box).textContent = msg;
      if (pct !== undefined) $('#hn-bar', box).style.width = pct + '%';
      if (hint !== undefined) $('#hn-hint', box).textContent = hint;
    };
    const finish = (ok, msg) => {
      finished = true;
      if (dismissed) { toast(msg, ok ? 'ok' : 'error', 12000); return; }
      show(msg, 100, '');
      const foot = $('.modal-foot', box);
      const b = document.createElement('button');
      b.type = 'button'; b.className = ok ? 'primary' : ''; b.textContent = 'Close';
      b.onclick = () => { closeFn(ok); resolve(ok); };
      foot.appendChild(b);
      $('#hn-bar', box).parentElement.classList.toggle('bad', !ok);
    };
    const tick = async () => {
      if (finished) return;
      let st;
      try {
        st = (await fetchJSON('GET', '/api/hostnet/status', undefined, 4000, node)).status;
        unreachableSince = null;
      } catch (e) {
        unreachableSince = unreachableSince || Date.now();
        const secs = Math.round((Date.now() - unreachableSince) / 1000);
        show(`Waiting for the server to answer… (${secs} s)`, undefined,
          secs > 150 ? 'Still no answer. If the change broke the connection, the old settings have been restored by now – try reloading this page, or open MyVirt at the server\'s previous address.' : undefined);
        return setTimeout(tick, 2000);
      }
      if (!st || st.nonce !== nonce) {
        if (Date.now() - started > 30000) return finish(false, 'The network helper did not pick up the request. Run update.sh (or install.sh) on the server and try again.');
        return setTimeout(tick, 1500);
      }
      if (st.state === 'working') show(HOSTNET_STEPS.working, 30);
      else if (st.state === 'waiting_confirm') {
        show(HOSTNET_STEPS.waiting_confirm, 70);
        if (!confirmed) {
          try { await fetchJSON('POST', '/api/hostnet/confirm', { nonce }, 4000, node); confirmed = true; } catch (e) { /* retried next tick */ }
        }
      } else if (st.state === 'done') return finish(true, st.message || 'Done.');
      else if (st.state === 'rolled_back' || st.state === 'failed') return finish(false, st.message || 'The change failed.');
      setTimeout(tick, 1500);
    };
    tick();
  });
}

async function createBridgeDialog(info) {
  const usable = info.nics.filter(n => n.usable);
  if (!usable.length) { toast('No wired network card is free for a bridge', 'error'); return null; }
  const taken = new Set([...info.bridges.map(b => b.name), ...info.nics.map(n => n.name)]);
  let name = 'br0';
  for (let i = 0; taken.has(name); i++) name = 'br' + i;
  const nicLabel = n => `${n.name}${n.speed ? ` (${n.speed >= 1000 ? n.speed / 1000 + ' Gbit/s' : n.speed + ' Mbit/s'})` : ''}`
    + (n.addrs.length ? ` – ${n.addrs.join(', ')}` : ' – no IP address (free for VMs)')
    + (n.default_route ? ' – carries this server\'s connection' : '') + (n.link ? '' : ' – no cable');
  const preferred = usable.find(n => n.default_route) || usable[0];
  const v = await formModal({
    title: 'Create a bridge', okLabel: 'Next', wide: true,
    intro: html`A bridge connects VMs directly to your network: they get an address from your router like any other device. Choose the network card that is plugged into that network.`,
    fields: [
      { name: 'nic', label: 'Network card', type: 'select', value: preferred.name, full: true, options: usable.map(n => ({ value: n.name, label: nicLabel(n) })) },
      { name: 'name', label: 'Bridge name', value: name, hint: 'br0, br1 … or vmbr0' },
    ],
    onSubmit: x => x,
  });
  if (!v) return null;
  const nic = info.nics.find(n => n.name === v.nic);
  const moving = nic && nic.addrs.length;
  const ok = await confirmDialog(`Create ${v.name} on ${v.nic}`, html`<div class="stack">
    ${moving ? html`<div>The server's address <b class="mono">${nic.addrs.join(', ')}</b> moves from <b>${v.nic}</b> to the new bridge <b>${v.name}</b>. The connection drops for a few seconds.</div>
      <div class="notice warn small">MyVirt asks your router for the same address, so it normally stays the same. If the router still hands out a different one, this page cannot reach the server any more and <b>the old settings are restored automatically after 2 minutes</b>. Safest: reserve the server's address in your router first (DHCP reservation for MAC <span class="mono">${nic.mac}</span>).</div>`
      : html`<div><b>${v.nic}</b> has no IP address, so the server's connection is not affected. The bridge is used only by VMs.</div>`}
    <div class="muted small">The current netplan files are backed up; the bridge can be removed again here, which restores them.</div></div>`,
  { okLabel: 'Create bridge' });
  if (!ok) return null;
  let r;
  try { r = await POST('/api/hostnet/bridges', { nic: v.nic, name: v.name }); } catch (e) { toast(e.message, 'error', 10000); return null; }
  return hostnetProgress(r.nonce, `Creating bridge ${v.name}`);
}

// ---------------------------------------------------------------- WireGuard
// Client connections of the host (wg-quick@<name>), changed by the same root
// helper as bridges, with the same confirm-or-rollback safety.
const HOSTNET_ACTION_LABEL = {
  create: 'creating bridge', remove: 'removing bridge', 'wg-set': 'saving WireGuard connection',
  'wg-up': 'connecting WireGuard', 'wg-down': 'disconnecting WireGuard', 'wg-remove': 'removing WireGuard connection',
  'wg-autostart': 'changing WireGuard autostart',
};
const hostnetLabel = st => `${HOSTNET_ACTION_LABEL[st.action] || st.action} ${st.target || st.bridge || ''}`.trim();
const isWgAction = a => String(a || '').startsWith('wg-');

// For helper actions that never wait for the browser's confirmation.
async function hostnetWait(nonce, okMsg) {
  const node = S.node;
  const started = Date.now();
  while (Date.now() - started < 30000) {
    await new Promise(r => setTimeout(r, 700));
    let st;
    try { st = (await fetchJSON('GET', '/api/hostnet/status', undefined, 4000, node)).status; } catch (e) { continue; }
    if (!st || st.nonce !== nonce) continue;
    if (st.state === 'done') { toast(okMsg || st.message, 'ok'); return true; }
    if (st.state === 'failed' || st.state === 'rolled_back') { toast(st.message || 'Failed', 'error', 12000); return false; }
    if (st.state === 'waiting_confirm') return hostnetProgress(nonce, 'Network change');
  }
  toast('The network helper did not answer. Run update.sh (or install.sh) on the server and try again.', 'error', 10000);
  return false;
}

function wgNameFromFile(fname) {
  let n = String(fname || '').replace(/\.conf$/i, '').toLowerCase().replace(/[^a-z0-9_-]/g, '-').replace(/^[^a-z]+/, '');
  return n.slice(0, 15) || 'wg0';
}

async function wgDialog(info, existing) {
  const taken = new Set((info.wg.tunnels || []).map(t => t.name));
  let name = 'wg0';
  for (let i = 1; !existing && taken.has(name); i++) name = 'wg' + i;
  let nameTouched = !!existing;
  const res = await modal({
    title: existing ? `Replace configuration of ${existing.name}` : 'Add WireGuard connection', wide: true,
    body: html`<div class="stack">
      <div class="muted">${existing ? 'Upload or paste the new configuration. It replaces the current one.' :
        html`Creates a VPN network for VMs: VMs whose network card uses it go to the internet (or to your office network) through this WireGuard connection – for example a VPN provider, your router's VPN (FRITZ!Box, OPNsense) or wg-easy. <b>This server itself and MyVirt keep using the normal connection.</b>`}</div>
      <div class="form-grid">
        <label class="field"><span>Name</span><input name="name" value="${existing ? existing.name : name}" ${raw(existing ? 'readonly' : '')} autocomplete="off" spellcheck="false">
          <small class="hint">e.g. wg0 or office – the VM network is then called vpn-&lt;name&gt;</small></label>
        <label class="field"><span>Configuration file (.conf)</span><input type="file" name="file" accept=".conf,text/plain"></label>
        <label class="field full"><span>… or paste the configuration</span><textarea name="config" class="mono" rows="12" spellcheck="false" autocomplete="off" placeholder="[Interface]&#10;PrivateKey = …&#10;Address = 10.8.0.2/24&#10;DNS = 10.8.0.1&#10;&#10;[Peer]&#10;PublicKey = …&#10;AllowedIPs = 10.8.0.0/24&#10;Endpoint = vpn.example.com:51820&#10;PersistentKeepalive = 25"></textarea></label>
        <label class="check"><input type="checkbox" name="connect" checked> <span>Connect now</span></label>
        <label class="check"><input type="checkbox" name="autostart" ${raw(existing && !existing.enabled ? '' : 'checked')}> <span>Connect at every boot</span></label>
      </div>
      <div class="muted small">For security, lines that run commands (PreUp, PostUp, PreDown, PostDown) are not accepted. The private key is stored only on the server (<span class="mono">/etc/wireguard</span>, readable by root) and is never shown again.</div>
    </div>`,
    onMount: form => {
      const nameEl = form.elements.namedItem('name');
      nameEl.addEventListener('input', () => { nameTouched = true; });
      form.elements.namedItem('file').addEventListener('change', async e => {
        const f = e.target.files[0];
        if (!f) return;
        if (f.size > 16384) { toast('That file is too large for a WireGuard configuration', 'error'); return; }
        form.elements.namedItem('config').value = await f.text();
        if (!nameTouched) nameEl.value = wgNameFromFile(f.name);
      });
    },
    buttons: [{ label: 'Cancel' }, {
      label: 'Next', cls: 'primary', submit: true, action: async form => {
        const v = {
          name: form.elements.namedItem('name').value.trim(), config: form.elements.namedItem('config').value,
          connect: form.elements.namedItem('connect').checked, autostart: form.elements.namedItem('autostart').checked,
          replace: !!existing,
        };
        if (!v.config.trim()) throw new Error('Choose a .conf file or paste the configuration');
        const check = await POST('/api/hostnet/wireguard/check', { name: v.name, config: v.config, replace: v.replace });
        return { v, check };
      },
    }],
  });
  if (!res || res === true) return null;
  const { v, check } = res;
  const sm = check.summary;
  const ok = await confirmDialog(existing ? `Replace ${v.name}` : `Add ${v.name}`, html`<div class="stack">
    <dl class="kv">
      <dt>VM network</dt><dd><b class="mono">${check.network}</b> <span class="muted small">– choose it as the network of a VM</span></dd>
      <dt>VPN address</dt><dd class="mono">${sm.address.join(', ')}</dd>
      ${sm.dns.length ? html`<dt>DNS</dt><dd class="mono">${sm.dns.join(', ')}</dd>` : ''}
      ${sm.peers.map((pr, i) => html`<dt>${sm.peers.length > 1 ? `Server ${i + 1}` : 'VPN server'}</dt><dd><span class="mono">${pr.endpoint || 'no endpoint (waits for the other side)'}</span>
        <div class="muted small">Routes into the tunnel: <span class="mono">${pr.allowed_ips.join(', ')}</span>${pr.keepalive ? ` · keepalive ${pr.keepalive} s` : ''}${pr.preshared_key ? ' · preshared key' : ''}</div></dd>`)}
      <dt>After saving</dt><dd>${v.connect ? 'connect now' : 'do not connect yet'}${v.autostart ? ', and at every boot' : ''}</dd>
    </dl>
    ${check.info.map(w => html`<div class="notice small">${w}</div>`)}
    ${check.warnings.map(w => html`<div class="notice warn small">${w}</div>`)}
  </div>`, { okLabel: v.connect ? 'Save and connect' : 'Save' });
  if (!ok) return null;
  let r;
  try { r = await POST('/api/hostnet/wireguard', v); } catch (e) { toast(e.message, 'error', 10000); return null; }
  return hostnetWait(r.nonce);
}

function wgPeerState(p, now) {
  if (!p.latest_handshake) return html`<span class="badge warn">no answer from the VPN server yet</span>`;
  const age = now - p.latest_handshake;
  return age < 180 ? html`<span class="badge ok">connected</span> <span class="muted small">handshake ${fmtDur(Math.max(1, Math.round(age)))} ago</span>`
    : html`<span class="badge warn">no handshake for ${fmtDur(Math.round(age))}</span>`;
}

function wgCard(info) {
  const busy = ['working', 'waiting_confirm'].includes(info.status.state);
  const wg = info.wg || { tunnels: [] };
  const now = wg.ts || info.now;
  const dis = raw(busy ? 'disabled' : '');
  const canAdd = info.available && wg.available !== false;
  const st = info.status;
  return html`<div class="card"><div class="card-head"><h3>VPN for VMs (WireGuard)</h3>
      ${canAdd ? html`<button class="sm primary" data-act="wg-add" ${dis}>${icon('plus')} Add VPN…</button>` : ''}</div>
    ${!busy && isWgAction(st.action) && st.nonce && ['failed', 'rolled_back'].includes(st.state) && Date.now() / 1000 - st.ts < 3600
      ? html`<div class="card-body"><div class="notice bad small">Last WireGuard change: ${st.message}</div></div>` : ''}
    ${wg.tunnels.length ? html`<div class="card-body flush table-wrap"><table class="tbl"><thead><tr><th>Name</th><th>Status</th><th>VM network</th><th>VPN server</th><th>Traffic</th><th>Used by</th><th>At boot</th><th></th></tr></thead><tbody>
      ${wg.tunnels.map(t => {
        const sm = t.summary || {};
        const peer = t.peers[0];
        const endpoint = (peer && peer.endpoint) || ((sm.peers || [])[0] || {}).endpoint || '';
        const rx = t.peers.reduce((a, x) => a + x.rx, 0), tx = t.peers.reduce((a, x) => a + x.tx, 0);
        return html`<tr>
          <td><b class="mono">${t.name}</b>${t.public_key ? html`<div class="muted small mono" title="Public key of this server – the VPN server needs it">${t.public_key.slice(0, 12)}…</div>` : ''}</td>
          <td>${t.up ? (peer ? wgPeerState(peer, now) : html`<span class="badge ok">up</span>`) : html`<span class="badge">disconnected</span>`}
            ${t.managed ? '' : html`<div class="muted small">set up outside MyVirt</div>`}</td>
          <td class="mono small">${t.network ? html`<b>${t.network}</b><div class="muted">${t.subnet}</div>` : '–'}</td>
          <td class="mono small">${endpoint || '–'}<div class="muted small">${sm.full_tunnel ? 'all internet traffic' : (sm.routes || []).join(', ')}</div></td>
          <td class="small">${t.up ? html`↓ ${fmtBytes(rx)} · ↑ ${fmtBytes(tx)}` : '–'}</td>
          <td class="small">${(t.used_by || []).length ? t.used_by.join(', ') : html`<span class="muted">${t.managed ? 'no VM yet' : '–'}</span>`}</td>
          <td>${t.managed ? html`<label class="check small"><input type="checkbox" data-act="wg-autostart" data-wg="${t.name}" ${raw(t.enabled ? 'checked' : '')} ${dis}> <span>${t.enabled ? 'yes' : 'no'}</span></label>` : (t.enabled ? 'yes' : 'no')}</td>
          <td class="actions">${t.managed ? html`
            ${t.up ? html`<button class="sm" data-act="wg-down" data-wg="${t.name}" ${dis}>Disconnect</button>` : html`<button class="sm" data-act="wg-up" data-wg="${t.name}" ${dis}>Connect</button>`}
            <button class="sm" data-act="wg-replace" data-wg="${t.name}" ${dis}>Replace config…</button>
            <button class="sm danger" data-act="wg-remove" data-wg="${t.name}" ${dis}>Remove</button>` : ''}</td></tr>`;
      })}
      </tbody></table></div>`
    : html`<div class="card-body muted">No VPN yet. Add a WireGuard configuration (.conf) to create a VPN network for VMs: VMs attached to it reach the internet only through the VPN, while this server and MyVirt keep using the normal connection.</div>`}
    ${wg.tunnels.some(t => t.managed) ? html`<div class="card-body muted small">To put a VM behind a VPN, choose its <b>vpn-…</b> network when creating the VM, or change the network card on the VM's Hardware tab. With "all internet traffic", those VMs are offline while the VPN is disconnected – they never use the normal connection.</div>` : ''}
    ${!info.available ? html`<div class="card-body"><div class="notice warn small">${info.reason}</div></div>`
      : wg.available === false ? html`<div class="card-body"><div class="notice warn small">WireGuard is not installed on this server. Run update.sh from the current MyVirt version (it installs the package wireguard-tools).</div></div>` : ''}
  </div>`;
}

async function wgAction(main, act, name) {
  const info = main._wg;
  const t = info && info.wg.tunnels.find(x => x.name === name);
  if (act === 'wg-add' || act === 'wg-replace') return wgDialog(info, act === 'wg-replace' ? t : null);
  if (act === 'wg-autostart') {
    let r;
    try { r = await POST(`/api/hostnet/wireguard/${encodeURIComponent(name)}/${t.enabled ? 'autostart-off' : 'autostart-on'}`); } catch (e) { toast(e.message, 'error'); return; }
    return hostnetWait(r.nonce);
  }
  const users = (t && t.used_by) || [];
  if (act === 'wg-down' && !(await confirmDialog(`Disconnect ${name}`, html`<div class="stack"><div>The VPN connection <b>${name}</b> is closed.</div>
    ${users.length ? html`<div class="notice warn small">VMs on <b>${t.network}</b> (${users.join(', ')}) lose their ${t.summary && t.summary.full_tunnel ? 'internet access' : 'access to the VPN networks'} until you connect again.</div>` : ''}</div>`, { okLabel: 'Disconnect', danger: true }))) return;
  if (act === 'wg-remove') {
    if (users.length) { toast(`The network ${t.network} is used by ${users.join(', ')}. Move these VMs to another network first (Hardware → network card).`, 'error', 10000); return; }
    if (!(await confirmDialog(`Remove ${name}`, html`<div>The WireGuard connection <b>${name}</b> and its VM network <b>${t ? t.network : ''}</b> are removed, and the configuration (including the private key) is deleted from the server.</div>`, { okLabel: 'Remove', danger: true }))) return;
  }
  let r;
  try {
    r = act === 'wg-remove' ? await DEL(`/api/hostnet/wireguard/${encodeURIComponent(name)}`)
      : await POST(`/api/hostnet/wireguard/${encodeURIComponent(name)}/${act === 'wg-up' ? 'up' : 'down'}`);
  } catch (e) { toast(e.message, 'error', 10000); return; }
  return hostnetWait(r.nonce);
}

// =====================================================================
// Virtual networks
// =====================================================================
const MODE_LABEL = { nat: 'NAT', routed: 'routed', route: 'routed', open: 'routed', isolated: 'isolated' };
const PROTO_SHORT = { tcp: 'TCP', udp: 'UDP', 'tcp+udp': 'TCP+UDP' };
// "192.168.122.1/255.255.255.0" -> "192.168.122.1/24"
const shortNet = a => { const [ip, mask] = String(a || '').split('/'); return mask && mask.includes('.') ? `${ip}/${mask.split('.').reduce((n, o) => n + (+o).toString(2).replace(/0/g, '').length, 0)}` : ip + (mask ? '/' + mask : ''); };
const netUrl = name => `/api/networks/${encodeURIComponent(name)}`;

async function netDialog(nets, name) {
  let n, managed = true;
  if (name) { const r = await GET(`${netUrl(name)}/edit`); n = r.settings; managed = r.managed; }
  else n = { mode: 'nat', subnet: (await GET('/api/networks/suggest')).subnet, dhcp: true, dhcp_start: '', dhcp_end: '', dns: [], domain: '', autostart: true, internet: true, lan: true, host: true, inbound: false, shared: false, peers: [], routes: [], leases: [] };
  const others = nets.filter(x => x.name !== name && !x.vpn && (x.managed || x.name === 'default'));
  return formModal({
    title: name ? `Settings of ${name}` : 'Create virtual network', wide: true, okLabel: name ? 'Save' : 'Create',
    intro: managed ? null : html`Up to now libvirt looks after <b>${name}</b>. When you save, MyVirt takes it over – the network restarts once and running machines are reconnected.`,
    fields: [
      ...(name ? [] : [{ name: 'name', label: 'Name', value: '', placeholder: 'e.g. servers', hint: 'Letters, digits, . _ -' }]),
      { name: 'mode', label: 'Type', type: 'select', value: n.mode, full: !!name, options: [
        { value: 'nat', label: 'NAT – machines share the address of the server' },
        { value: 'routed', label: 'Routed – machines keep their own addresses' },
        { value: 'isolated', label: 'Isolated – no way out, only machines among themselves' }] },
      { name: 'i-routed', type: 'info', cls: 'notice small', show: v => v.mode === 'routed', html: 'Your router needs a route to this subnet with the address of this server as gateway, otherwise answers do not find their way back.' },
      { name: 'subnet', label: 'Subnet', value: n.subnet, hint: 'The server gets the first address' },
      { name: 'domain', label: 'Domain (optional)', value: n.domain, placeholder: 'e.g. lab.home', hint: 'Machines can be reached by name.domain inside the network' },
      { name: 'internet', label: 'Internet access', type: 'checkbox', value: n.internet, full: true, show: v => v.mode !== 'isolated' },
      { name: 'lan', label: 'Access to your home network (the network the server is in)', type: 'checkbox', value: n.lan, full: true, show: v => v.mode !== 'isolated' },
      { name: 'inbound', label: 'Devices in your home network may open connections to the machines', type: 'checkbox', value: n.inbound, full: true, show: v => v.mode === 'routed' },
      { name: 'host', label: 'Access to services of this server (DHCP and DNS always work)', type: 'checkbox', value: n.host, full: true },
      { name: 'shared', label: 'Reachable from linked servers', type: 'checkbox', value: n.shared, full: true, hint: 'Machines on servers whose networks are connected to this one (see Linked servers) can talk to machines in this network' },
      { name: 'peers', label: 'May talk to these networks (both ways)', type: 'multi', inline: true, value: n.peers, options: others.map(x => ({ value: x.name, label: x.name })), empty: 'There is no other virtual network yet' },
      { name: 'dhcp', label: 'Hand out addresses automatically (DHCP)', type: 'checkbox', value: n.dhcp, full: true },
      { name: 'dhcp_start', label: 'First address', value: n.dhcp_start, placeholder: 'automatic', show: v => v.dhcp },
      { name: 'dhcp_end', label: 'Last address', value: n.dhcp_end, placeholder: 'automatic', show: v => v.dhcp },
      { name: 'dns', label: 'DNS servers (optional)', value: n.dns.join(', '), placeholder: 'those of the server', hint: 'Separated by commas' },
      { name: 'routes', label: 'Extra routes (optional)', type: 'textarea', full: true, mono: true, rows: 2, value: n.routes.map(r => `${r.to} via ${r.via}`).join('\n'), placeholder: '10.99.0.0/24 via ' + n.subnet.replace(/\d+\/\d+$/, '2'), hint: 'Networks behind a machine in this network, one per line' },
      { name: 'autostart', label: 'Start at boot', type: 'checkbox', value: n.autostart, full: true },
    ],
    onSubmit: async v => {
      const routes = v.routes.split('\n').map(l => l.trim()).filter(Boolean).map(l => {
        const m = l.match(/^(\S+)\s+(?:via\s+)?(\S+)$/);
        if (!m) throw new Error(`Route "${l}" must look like: 10.99.0.0/24 via 10.20.1.2`);
        return { to: m[1], via: m[2] };
      });
      const moved = name && v.subnet.trim() !== n.subnet;  // an old range does not fit into a new subnet
      const same = k => moved && v[k] === n[k];
      const b = { ...v, routes, dns: v.dns.split(/[\s,]+/).filter(Boolean), leases: n.leases, dhcp_start: same('dhcp_start') ? '' : v.dhcp_start, dhcp_end: same('dhcp_end') ? '' : v.dhcp_end };
      const r = name ? await PUT(netUrl(name), b) : await POST('/api/networks', b);
      toast(name ? 'Network saved' : `Network ${v.name} created`, 'ok');
      return showNote(r);
    },
  });
}

async function forwardDialog(nets, name) {
  const usable = nets.filter(n => !n.vpn && n.forward !== 'isolated' && (!name || n.name === name));
  if (!usable.length) { toast('Port forwards need a NAT or routed network', 'error'); return null; }
  const targets = (await Promise.all(usable.map(n => GET(`${netUrl(n.name)}/devices`)))).flatMap((l, i) => l.filter(d => d.id).map(d => ({ ...d, net: usable[i].name })));
  const manual = usable.map(n => ({ value: 'net:' + n.name, label: `An address in ${n.name} …` }));
  return formModal({
    title: 'Add port forward', wide: true, okLabel: 'Add',
    intro: 'Connections to a port of this server are passed on to a machine, so it can be reached from your home network (or from the internet, if your router forwards the port to this server).',
    fields: [
      { name: 'to', label: 'To machine', type: 'select', value: '', full: true, options: [...targets.map((t, i) => ({ value: i, label: `${t.name} (${t.net}${t.ip ? ', ' + t.ip : ''})` })), ...manual] },
      { name: 'ip', label: 'Address of the machine', value: '', full: true, show: v => String(v.to).startsWith('net:') },
      { name: 'proto', label: 'Protocol', type: 'select', value: 'tcp', options: [{ value: 'tcp', label: 'TCP' }, { value: 'udp', label: 'UDP' }, { value: 'tcp+udp', label: 'TCP + UDP' }] },
      { name: 'port', label: 'Port of the server', value: '', placeholder: 'e.g. 8080 or 27015-27020' },
      { name: 'to_port', label: 'Port of the machine', type: 'number', value: '', min: 1, max: 65535, placeholder: 'the same', hint: 'e.g. 80' },
      { name: 'source', label: 'Only from (optional)', value: '', placeholder: 'e.g. 192.168.1.0/24', hint: 'Empty: from everywhere' },
      { name: 'comment', label: 'Note (optional)', value: '', full: true },
    ],
    onSubmit: async v => {
      const m = v.port.trim().match(/^(\d+)(?:\s*-\s*(\d+))?$/);
      if (!m) throw new Error('Enter a port (8080) or a range (27015-27020)');
      const t = targets[+v.to], net = t ? t.net : v.to.slice(4);
      const r = await POST(`${netUrl(net)}/forwards`, { proto: v.proto, port: +m[1], port_end: m[2] ? +m[2] : null, to_port: v.to_port, source: v.source.trim(), comment: v.comment, ...(t ? { guest_mac: t.mac } : { to: v.ip.trim() }) });
      toast('Port forward added', 'ok');
      return showNote(r);
    },
  });
}

function forwardsTable(nets, withNet) {
  const rows = nets.flatMap(n => ((n.settings || {}).forwards || []).map((f, i) => ({ ...f, i, net: n.name, guests: n.guests })));
  if (!rows.length) return null;
  const range = (a, b) => (b && b !== a ? `${a}-${b}` : a);
  return html`<table class="tbl"><thead><tr><th>On</th><th>Server port</th><th>To</th>${withNet ? html`<th>Network</th>` : ''}<th>Allowed from</th><th>Note</th><th></th></tr></thead><tbody>
    ${rows.map(f => html`<tr class="${f.enabled ? '' : 'off'}"><td><input type="checkbox" data-fwd="toggle" data-net="${f.net}" data-i="${f.i}" ${raw(f.enabled ? 'checked' : '')} title="Forward is active"></td>
      <td><b class="mono">${range(f.port, f.port_end)}</b> <span class="muted small">${PROTO_SHORT[f.proto]}</span></td><td class="mono small">${f.to}:${range(f.to_port, f.to_port + (f.port_end || f.port) - f.port)}</td>
      ${withNet ? html`<td>${f.net}</td>` : ''}<td class="mono small">${f.source || html`<span class="muted">everywhere</span>`}</td><td class="small">${f.comment}</td>
      <td class="actions"><button class="sm danger" data-fwd="del" data-net="${f.net}" data-i="${f.i}" data-port="${f.port}">Remove</button></td></tr>`)}</tbody></table>`;
}
async function forwardClick(b, load) {
  const url = `${netUrl(b.dataset.net)}/forwards/${b.dataset.i}`;
  if (b.dataset.fwd === 'toggle') await run(() => PUT(`${url}?enabled=${b.checked}`), b.checked ? 'Port forward turned on' : 'Port forward turned off');
  else if (await confirmDialog('Remove port forward', html`Stop forwarding port <b>${b.dataset.port}</b>?`, { okLabel: 'Remove', danger: true })) await run(() => DEL(`${url}?port=${b.dataset.port}`), 'Port forward removed');
  return load();
}
async function deleteNet(n) {
  if (n.used_by.length) { toast(`${n.name} is used by ${n.used_by.join(', ')}. Move these machines to another network first.`, 'error', 10000); return false; }
  if (!(await confirmDialog(`Delete ${n.name}`, html`Delete the virtual network <b>${n.name}</b> with its port forwards and firewall rules?`, { okLabel: 'Delete', danger: true }))) return false;
  return run(() => DEL(netUrl(n.name)), 'Network deleted');
}
const accessText = n => {
  const s = n.settings;
  if (n.vpn) return `only through the VPN ${n.vpn}`;
  if (n.forward === 'isolated') return s && s.peers.length ? 'only ' + s.peers.join(', ') : 'none';
  if (!s) return 'internet, home network';
  return [s.internet && 'internet', s.lan && 'home network', ...s.peers, s.shared && 'linked servers'].filter(Boolean).join(', ') || 'none';
};

async function viewNetwork(main, alive) {
  async function load() {
    const [n, hn] = await Promise.all([GET('/api/networks'), GET('/api/hostnet')]);
    if (!alive()) return;
    main._hn = hn;
    main._nets = n.networks;
    const forwards = forwardsTable(n.networks, true);
    const busy = ['working', 'waiting_confirm'].includes(hn.status.state);
    setHTML(main, html`
      <div class="page-head"><h1>Network</h1></div>
      <div class="stack">
        ${n.agent ? '' : html`<div class="notice warn">The MyVirt agent is not running, so networks cannot be changed. Run update.sh from the current MyVirt version on the server.</div>`}
        <div class="card"><div class="card-head"><h3>Virtual networks</h3><button class="sm primary" data-act="net-add" ${raw(n.agent ? '' : 'disabled')}>${icon('plus')} Create network</button></div><div class="card-body flush table-wrap">
          <table class="tbl"><thead><tr><th>Name</th><th>Type</th><th>Subnet</th><th>Machines may reach</th><th>Used by</th><th>Status</th><th></th></tr></thead><tbody>
          ${n.networks.map(x => html`<tr class="clickable" data-open="${x.name}"><td><b>${x.name}</b></td><td>${x.vpn ? 'VPN' : MODE_LABEL[x.forward] || x.forward}</td>
            <td class="mono small">${x.settings ? x.settings.subnet : shortNet(x.address)}</td><td class="small">${accessText(x)}</td>
            <td class="small">${x.used_by.length ? x.used_by.join(', ') : html`<span class="muted">–</span>`}</td>
            <td class="nowrap">${x.active ? html`<span class="badge ok">active</span>` : html`<span class="badge">stopped</span>`}</td>
            <td class="actions">${x.vpn ? '' : html`<button class="sm" data-act="net-edit" data-name="${x.name}">Settings</button>`} <button class="sm" data-act="net-open" data-name="${x.name}">Open</button></td></tr>`)}
          </tbody></table></div></div>
        <div class="card"><div class="card-head"><h3>Port forwards</h3><button class="sm" data-act="fwd-add" ${raw(n.agent ? '' : 'disabled')}>${icon('plus')} Add port forward</button></div>
          ${forwards ? html`<div class="card-body flush table-wrap">${forwards}</div>` : html`<div class="card-body muted">None. Machines in a NAT network cannot be reached from outside; a port forward makes one service of a machine reachable through the address of this server.</div>`}</div>
        <div class="card"><div class="card-head"><h3>Host bridges</h3>
          ${hn.available ? html`<button class="sm primary" data-act="br-create" ${raw(busy ? 'disabled' : '')}>${icon('plus')} Create bridge…</button>` : ''}</div>
          ${busy ? html`<div class="card-body"><div class="notice warn">A network change (${hostnetLabel(hn.status)}) is in progress. <button class="sm" data-act="br-progress">Show progress</button></div></div>` : ''}
          ${!busy && !isWgAction(hn.status.action) && hn.status.nonce && ['failed', 'rolled_back'].includes(hn.status.state) && Date.now() / 1000 - hn.status.ts < 3600
            ? html`<div class="card-body"><div class="notice bad small">Last network change: ${hn.status.message}</div></div>` : ''}
          ${hn.bridges.length ? html`<div class="card-body flush table-wrap"><table class="tbl"><thead><tr><th>Bridge</th><th>Network card</th><th>Server address</th><th>Used by</th><th></th></tr></thead><tbody>
            ${hn.bridges.map(b => html`<tr><td class="mono"><b>${b.name}</b></td><td class="mono">${b.ports.join(', ') || '–'}</td>
              <td class="mono small">${b.addrs.join(', ') || html`<span class="muted">none (VMs only)</span>`}</td>
              <td>${b.used_by.length ? b.used_by.join(', ') : html`<span class="muted">–</span>`}</td>
              <td class="actions">${b.managed ? html`<button class="sm danger" data-act="br-remove" data-br="${b.name}" ${raw(busy ? 'disabled' : '')}>Remove</button>` : ''}</td></tr>`)}
            </tbody></table></div>` : html`<div class="card-body muted">No host bridge yet. Machines use virtual networks: they can reach the internet, but other devices on your network can reach them only through port forwards.${hn.available ? ' Create a bridge to give machines their own address on your network.' : ''}</div>`}
          <div class="card-body">
          ${hn.available ? '' : html`<div class="notice warn small">${hn.reason}</div>`}
          <details><summary>Set up a bridge by hand instead</summary>
            <p class="small">Needed only if the automatic setup refuses (e.g. Wi-Fi, NetworkManager, VLANs). Edit <code>/etc/netplan/50-cloud-init.yaml</code> (name may differ), replacing <code>eno1</code> with your NIC, then run <code>sudo netplan try</code>:</p>
            <pre class="mono small" style="background:var(--panel-2);padding:12px;border-radius:6px;overflow-x:auto">network:
  version: 2
  ethernets:
    eno1:
      dhcp4: false
  bridges:
    br0:
      interfaces: [eno1]
      dhcp4: true
      parameters:
        stp: false
        forward-delay: 0</pre></details>
        </div></div>
        <div id="wg-card">${main._wg ? wgCard(main._wg) : html`<div class="card"><div class="card-head"><h3>VPN for VMs (WireGuard)</h3></div><div class="card-body muted">Loading…</div></div>`}</div>
      </div>`);
  }
  async function loadWg() {
    const info = await GET('/api/hostnet/wireguard');
    if (!alive()) return;
    main._wg = info;
    const el = $('#wg-card', main);
    // do not redraw under an open checkbox click / while a dialog is open
    if (el && !document.querySelector('.modal-bg')) setHTML(el, wgCard(info));
  }
  main.onclick = async e => {
    const a = e.target.closest('[data-act]');
    if (a && a.dataset.act === 'br-create') { await createBridgeDialog(main._hn); await refreshVMs(); return load(); }
    if (a && a.dataset.act === 'br-progress') { await hostnetProgress(main._hn.status.nonce, `Network change: ${hostnetLabel(main._hn.status)}`); await load(); return loadWg(); }
    if (a && isWgAction(a.dataset.act)) {
      if (a.dataset.act === 'wg-autostart') e.preventDefault();
      await wgAction(main, a.dataset.act, a.dataset.wg);
      await load();
      return loadWg();
    }
    if (a && a.dataset.act === 'br-remove') {
      const br = a.dataset.br;
      const hb = main._hn.bridges.find(x => x.name === br);
      if (!(await confirmDialog(`Remove bridge ${br}`, html`<div class="stack"><div>The network settings from before the bridge was created are restored${hb && hb.addrs.length ? html` and the server's address moves back to <b class="mono">${(main._hn.last_change || {}).nic || 'the network card'}</b>` : ''}. The connection may drop for a few seconds; if the server is not reachable afterwards, the bridge comes back automatically after 2 minutes.</div></div>`, { okLabel: 'Remove bridge', danger: true }))) return;
      let r;
      try { r = await DEL(`/api/hostnet/bridges/${encodeURIComponent(br)}`); } catch (ex) { toast(ex.message, 'error', 10000); return; }
      await hostnetProgress(r.nonce, `Removing bridge ${br}`);
      return load();
    }
    const f = e.target.closest('[data-fwd]');
    if (f) return forwardClick(f, load);
    if (a && a.dataset.act === 'net-add') { if (await netDialog(main._nets)) load(); return; }
    if (a && a.dataset.act === 'net-edit') { if (await netDialog(main._nets, a.dataset.name)) load(); return; }
    if (a && a.dataset.act === 'fwd-add') { if (await forwardDialog(main._nets)) load(); return; }
    const o = e.target.closest('[data-open]');
    if (o) go('#/network/' + encodeURIComponent(o.dataset.open));
  };
  main._wg = null;
  await load();
  loadWg().catch(e => { const el = $('#wg-card', main); if (el && alive()) setHTML(el, html`<div class="notice bad">${e.message}</div>`); });
  every(10000, loadWg);
}

// ---------------------------------------------------------------- one network
async function viewNet(main, alive, name) {
  let nets, n, devs;
  async function load() {
    [nets, devs] = await Promise.all([GET('/api/networks').then(r => r.networks), GET(`${netUrl(name)}/devices`)]);
    if (!alive()) return;
    n = nets.find(x => x.name === name);
    if (!n) throw new Error('This network does not exist any more');
    const s = n.settings || {}, forwards = forwardsTable([n], false);
    const own = !n.vpn;
    setHTML(main, html`
      <div class="page-head"><h1><a href="${link('#/network')}">Network</a> / ${name} ${n.active ? html`<span class="badge ok">active</span>` : html`<span class="badge">stopped</span>`}</h1><div class="actions">
        ${own ? html`<button data-act="edit">${icon('settings')} Settings</button>` : ''}
        <button data-act="${n.active ? 'stop' : 'start'}">${n.active ? 'Stop' : 'Start'}</button>
        ${own ? html`<button class="danger" data-act="delete">${icon('trash')} Delete</button>` : ''}</div></div>
      <div class="stack">
        <div class="card"><div class="card-body"><dl class="kv">
          <dt>Type</dt><dd>${n.vpn ? `VPN through the WireGuard connection ${n.vpn}` : MODE_LABEL[n.forward] || n.forward}</dd>
          <dt>Subnet</dt><dd class="mono">${s.subnet || shortNet(n.address)}</dd>
          <dt>Addresses (DHCP)</dt><dd class="mono">${n.dhcp || 'off'}</dd>
          <dt>Machines may reach</dt><dd>${accessText(n)}${own && s.host === false ? html` <span class="muted">– not the services of this server</span>` : ''}</dd>
          ${(s.dns || []).length ? html`<dt>DNS</dt><dd class="mono">${s.dns.join(', ')}</dd>` : ''}
          ${(s.routes || []).length ? html`<dt>Extra routes</dt><dd class="mono">${s.routes.map(r => html`<div>${r.to} via ${r.via}</div>`)}</dd>` : ''}
          <dt>Bridge on the server</dt><dd class="mono">${n.bridge}</dd>
          <dt>Start at boot</dt><dd>${n.autostart ? 'yes' : 'no'}</dd></dl></div></div>
        <div class="card"><div class="card-head"><h3>Connected machines</h3></div>${devs.length ? html`<div class="card-body flush table-wrap"><table class="tbl"><thead><tr><th>Machine</th><th>Address</th><th>MAC</th><th></th></tr></thead><tbody>
          ${devs.map((d, i) => html`<tr><td>${d.id ? html`<a href="${guestLink({ uuid: d.id, type: d.type, node: S.node })}"><b>${d.name}</b></a>` : d.name}${d.running ? '' : html` <span class="muted small">off</span>`}</td>
            <td class="mono">${d.ip || html`<span class="muted">–</span>`} ${d.fixed ? html`<span class="badge ok" title="Always gets this address">fixed</span>` : ''}</td><td class="mono small">${d.mac}</td>
            <td class="actions">${own && s.dhcp !== false ? html`<button class="sm" data-act="fix" data-i="${i}">${d.fixed ? 'Change address' : 'Fixed address'}</button>` : ''}</td></tr>`)}</tbody></table></div>` : html`<div class="empty">No machine uses this network</div>`}</div>
        ${own && n.forward !== 'isolated' ? html`<div class="card"><div class="card-head"><h3>Port forwards</h3><button class="sm" data-act="fwd-add">${icon('plus')} Add port forward</button></div>
          ${forwards ? html`<div class="card-body flush table-wrap">${forwards}</div>` : html`<div class="card-body muted">None</div>`}</div>` : ''}
        ${own ? html`<div class="card"><div class="card-head"><h3>Firewall rules</h3><span class="muted small">the first match counts</span><button class="sm" data-act="rule-add">${icon('plus')} Add rule</button></div>
          <div class="card-body flush" id="net-rules"></div>
          <div class="card-body muted small">Optional. These rules apply to traffic between this network and everything else, before the settings above. Traffic between machines in the same network is controlled by the firewall of each machine.</div></div>` : ''}
      </div>`);
    if (own) main._rules = ruleEditor($('#net-rules'), s.rules || [], rules => PUT(`${netUrl(name)}/rules`, { rules }), 'No rules – the settings of the network apply');
  }
  async function fixDialog(d) {
    const cur = await GET(`${netUrl(name)}/edit`);
    const s = cur.settings, lease = s.leases.find(l => l.mac === d.mac);
    return formModal({
      title: `Address of ${d.name}`, okLabel: 'Save', intro: 'The machine always gets this address from DHCP. It takes effect when the machine asks for an address the next time (restart it to be sure).',
      fields: [{ name: 'ip', label: 'Fixed address', value: lease ? lease.ip : d.ip, full: true, hint: lease ? 'Leave empty to remove the fixed address' : '' }],
      onSubmit: v => {
        const leases = s.leases.filter(l => l.mac !== d.mac);
        if (v.ip.trim()) leases.push({ mac: d.mac, ip: v.ip.trim(), name: lease ? lease.name : d.name.replace(/[^A-Za-z0-9-]/g, '-') });
        const { bridge, forwards, rules, ...rest } = s;
        return PUT(netUrl(name), { ...rest, leases }).then(r => { toast('Saved', 'ok'); return showNote(r); });
      },
    });
  }
  main.onclick = async e => {
    const f = e.target.closest('[data-fwd]');
    if (f) return forwardClick(f, load);
    const a = e.target.closest('[data-act]');
    if (!a) return;
    switch (a.dataset.act) {
      case 'edit': if (await netDialog(nets, name)) load(); return;
      case 'fix': if (await fixDialog(devs[+a.dataset.i])) load(); return;
      case 'fwd-add': if (await forwardDialog(nets, name)) load(); return;
      case 'rule-add': return main._rules.add();
      case 'delete': if (await deleteNet(n)) go('#/network'); return;
      case 'stop':
        if (!(await confirmDialog('Stop network', html`Stop <b>${name}</b>? <p>Running machines connected to it <b>lose their network connection</b>. VMs have to be shut down and started again after the network was started.</p>`, { okLabel: 'Stop network', danger: true }))) return;
        // falls through
      case 'start': if (await run(() => POST(`${netUrl(name)}/${a.dataset.act}`), a.dataset.act === 'stop' ? 'Network stopped' : 'Network started')) load();
    }
  };
  await load();
}
