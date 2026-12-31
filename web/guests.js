'use strict';
/* MyVirt web UI – what VMs and containers have in common (snapshots, firewall, moving to
   another server), physical disks, and the container pages. */

// =====================================================================
// snapshots (same API for VMs and containers, `base` is the machine's API path)
// =====================================================================
async function tabSnapshots(body, alive, guest, base, changed) {
  let d;
  async function load() {
    d = await GET(`${base}/snapshots`);
    if (!alive()) return;
    setHTML(body, html`<div class="card"><div class="card-head"><h3>Snapshots</h3>
        <button class="sm primary" data-snap="new" ${raw(d.possible ? '' : 'disabled')}>${icon('camera')} Take snapshot</button></div>
      ${d.reason ? html`<div class="card-body"><div class="notice warn small">${d.reason}</div></div>` : ''}
      ${d.snapshots.length ? html`<div class="card-body flush table-wrap"><table class="tbl"><thead><tr><th>Name</th><th>Taken</th><th>Contains</th><th></th></tr></thead><tbody>
        ${d.snapshots.map((s, i) => html`<tr><td><b>${s.name}</b>${s.description ? html`<div class="muted small">${s.description}</div>` : ''}</td>
          <td class="nowrap" title="${fmtTime(s.created)}">${fmtAgo(s.created)}</td><td>${s.memory ? 'disks + running state' : guest.type === 'ct' ? 'files' : 'disks'}</td>
          <td class="actions"><button class="sm" data-snap="revert" data-i="${i}">Go back to this</button> <button class="sm danger" data-snap="delete" data-i="${i}">Delete</button></td></tr>`)}
        </tbody></table></div>` : html`<div class="empty">No snapshots. Take one before an update or a risky change – going back takes seconds.</div>`}
      <div class="card-body muted small">Snapshots are kept inside the machine's own disk, so they are lost together with it. Against a broken disk, use <b>Backups</b>.
        ${(d.excluded || []).length ? html`Not included: ${d.excluded.join(', ')}.` : ''}</div></div>`);
  }
  const start = async (promise, text) => {
    const r = await run(() => promise);
    if (!r) return;
    toast(text, 'info');
    watchTask(r.task, () => { if (alive()) { load().catch(() => {}); changed(); } });
  };
  body.onclick = async e => {
    const b = e.target.closest('[data-snap]');
    if (!b) return;
    const s = d.snapshots[+b.dataset.i];
    const url = s && `${base}/snapshots/${encodeURIComponent(s.name)}`;
    if (b.dataset.snap === 'new') {
      const v = await formModal({
        title: `Snapshot of ${guest.name}`, okLabel: 'Take snapshot',
        intro: d.memory && guest.type !== 'ct' ? 'The machine keeps running; it pauses while its memory is saved.' : null,
        fields: [{ name: 'name', label: 'Name (optional)', value: '', placeholder: 'e.g. before-update', full: true, hint: 'Empty: date and time' },
          { name: 'description', label: 'Note (optional)', value: '', full: true }],
        onSubmit: x => POST(`${base}/snapshots`, x),
      });
      if (v) start(Promise.resolve(v), 'Taking the snapshot…');
    } else if (b.dataset.snap === 'revert') {
      const v = await formModal({
        title: `Go back to "${s.name}"`, okLabel: 'Go back', danger: true,
        intro: html`<b>${guest.name}</b> returns to the state of ${fmtTime(s.created)}. Everything changed since then is discarded${s.memory ? '; it continues running exactly where it was' : ''}.`,
        fields: [{ name: 'save_current', label: 'Save the present state as a snapshot first', type: 'checkbox', value: d.possible, full: true }],
        onSubmit: x => POST(`${url}/revert`, x),
      });
      if (v) start(Promise.resolve(v), 'Going back…');
    } else if (await confirmDialog('Delete snapshot', html`Delete the snapshot <b>${s.name}</b>? The machine itself does not change.`, { okLabel: 'Delete', danger: true })) {
      start(DEL(url), 'Deleting the snapshot…');
    }
  };
  await load();
}

// =====================================================================
// firewall rules (used for single machines and for whole networks)
// =====================================================================
const PROTO_LABEL = { any: 'any protocol', tcp: 'TCP', udp: 'UDP', 'tcp+udp': 'TCP + UDP', icmp: 'ping (ICMP)' };
const opts = o => Object.entries(o).map(([value, label]) => ({ value, label }));

function ruleDialog(r) {
  return formModal({
    title: r ? 'Change rule' : 'Add rule', wide: true, okLabel: r ? 'Save' : 'Add',
    fields: [
      { name: 'dir', label: 'Direction', type: 'select', value: r ? r.dir : 'in', options: [{ value: 'in', label: 'Incoming – somebody connects to the machine' }, { value: 'out', label: 'Outgoing – the machine connects to somebody' }] },
      { name: 'action', label: 'Action', type: 'select', value: r ? r.action : 'allow', options: opts({ allow: 'Allow', block: 'Block' }) },
      { name: 'proto', label: 'Protocol', type: 'select', value: r ? r.proto : 'tcp', options: opts(PROTO_LABEL) },
      { name: 'ports', label: 'Ports', value: r ? r.ports : '', placeholder: 'e.g. 22, 80, 8000-8100', hint: 'Empty: all ports', show: v => ['tcp', 'udp', 'tcp+udp'].includes(v.proto) },
      { name: 'addr', label: 'Other side (optional)', value: r ? r.addr : '', placeholder: 'e.g. 192.168.1.0/24', hint: 'Address or network. Empty: everybody' },
      { name: 'comment', label: 'Note (optional)', value: r ? r.comment : '' },
    ],
    onSubmit: v => ({ enabled: r ? r.enabled : true, ...v, ports: ['any', 'icmp'].includes(v.proto) ? '' : v.ports }),
  });
}
// Draws the rules into `box`; every change is saved at once through save(rules).
function ruleEditor(box, rules, save, empty) {
  const draw = () => setHTML(box, html`${rules.length ? html`<div class="table-wrap"><table class="tbl"><thead><tr><th>On</th><th>Direction</th><th>Action</th><th>What</th><th>Other side</th><th>Note</th><th></th></tr></thead><tbody>
    ${rules.map((r, i) => html`<tr class="${r.enabled ? '' : 'off'}"><td><input type="checkbox" data-rule="toggle" data-i="${i}" ${raw(r.enabled ? 'checked' : '')} title="Rule is active"></td>
      <td>${r.dir === 'in' ? 'incoming' : 'outgoing'}</td><td><span class="badge ${r.action === 'allow' ? 'ok' : 'bad'}">${r.action}</span></td>
      <td>${PROTO_LABEL[r.proto]}${r.ports ? html` <span class="mono">${r.ports}</span>` : ''}</td><td class="mono small">${r.addr || html`<span class="muted">everybody</span>`}</td><td class="small">${r.comment}</td>
      <td class="actions"><button class="sm icon" data-rule="up" data-i="${i}" title="Earlier" ${raw(i ? '' : 'disabled')}>${icon('up')}</button> <button class="sm icon" data-rule="down" data-i="${i}" title="Later" ${raw(i < rules.length - 1 ? '' : 'disabled')}>${icon('down')}</button>
        <button class="sm" data-rule="edit" data-i="${i}">Edit</button> <button class="sm danger" data-rule="del" data-i="${i}">Remove</button></td></tr>`)}
    </tbody></table></div>` : html`<div class="empty">${empty}</div>`}`);
  // Shown at once, saved one after the other: a second change while the first is still being
  // saved must not undo it. If saving fails, the last saved state comes back.
  let saved = rules, queue = Promise.resolve();
  const store = next => {
    rules = next;
    draw();
    queue = queue.then(async () => { if (await run(() => save(next), 'Firewall saved')) saved = next; else { rules = saved; draw(); } });
  };
  box.onclick = async e => {
    const b = e.target.closest('[data-rule]');
    if (!b) return;
    const i = +b.dataset.i, next = rules.map(r => ({ ...r }));
    if (b.dataset.rule === 'toggle') next[i].enabled = b.checked;
    if (b.dataset.rule === 'up') [next[i - 1], next[i]] = [next[i], next[i - 1]];
    if (b.dataset.rule === 'down') [next[i + 1], next[i]] = [next[i], next[i + 1]];
    if (b.dataset.rule === 'del') next.splice(i, 1);
    if (b.dataset.rule === 'edit') { const r = await ruleDialog(rules[i]); if (!r) return; next[i] = r; }
    store(next);
  };
  draw();
  return { add: async () => { const r = await ruleDialog(null); if (r) store([...rules, r]); } };
}

async function tabFirewall(body, alive, guest) {
  const url = `/api/firewall/${guest.uuid}`;
  let fw = await GET(url);
  if (!alive()) return;
  let last = Promise.resolve();  // one after the other, see ruleEditor
  const save = change => {
    const p = last.then(() => PUT(url, { enabled: fw.enabled, in: fw.in, out: fw.out, rules: fw.rules, ...change })).then(r => { Object.assign(fw, change); return r; });
    last = p.catch(() => {});
    return p;
  };
  let editor;
  function draw() {
    setHTML(body, html`<div class="stack">
      ${fw.agent ? '' : html`<div class="notice warn">The MyVirt agent is not running, so the firewall cannot be changed. Run update.sh on the server.</div>`}
      <div class="card"><div class="card-head"><h3>Firewall of ${guest.name}</h3>${fw.enabled ? html`<span class="badge ok">on</span>` : html`<span class="badge">off</span>`}
          <button class="sm ${fw.enabled ? '' : 'primary'}" data-fw="toggle" ${raw(fw.cards || fw.enabled ? '' : 'disabled title="The machine has no network card"')}>${fw.enabled ? 'Turn off' : 'Turn on'}</button></div>
        <div class="card-body stack">
          <div class="muted small">Optional. It works outside the machine, on all of its network cards, and also protects it from other machines in the same network. Answers to connections that were allowed always pass.</div>
          ${fw.enabled ? html`<div class="form-grid">
            ${fieldHtml({ name: 'in', label: 'Incoming connections', type: 'select', value: fw.in, options: opts({ block: 'Block, except what the rules allow', allow: 'Allow, except what the rules block' }) })}
            ${fieldHtml({ name: 'out', label: 'Outgoing connections', type: 'select', value: fw.out, options: opts({ allow: 'Allow, except what the rules block', block: 'Block, except what the rules allow' }) })}</div>` : ''}</div></div>
      ${fw.enabled ? html`<div class="card"><div class="card-head"><h3>Rules</h3><span class="muted small">the first match counts</span><button class="sm" data-fw="add">${icon('plus')} Add rule</button></div><div class="card-body flush" id="fw-rules"></div></div>` : ''}</div>`);
    if (fw.enabled) editor = ruleEditor($('#fw-rules', body), fw.rules, rules => save({ rules }), fw.in === 'block' ? 'No rules: nobody can connect to this machine. Add a rule for each service, e.g. TCP 22 for SSH.' : 'No rules yet');
  }
  body.onclick = async e => {
    const b = e.target.closest('[data-fw]');
    if (!b) return;
    if (b.dataset.fw === 'add') return editor.add();
    if (await run(() => save({ enabled: !fw.enabled }), fw.enabled ? 'Firewall turned off' : 'Firewall turned on') && alive()) draw();
  };
  body.onchange = async e => {
    if (!['in', 'out'].includes(e.target.name)) return;
    await run(() => save({ [e.target.name]: e.target.value }), 'Firewall saved');
    if (alive()) draw();
  };
  draw();
}

// =====================================================================
// move / copy to another server
// =====================================================================
async function moveDialog(guest) {
  const from = S.node, ct = guest.type === 'ct';
  const targets = [...(from ? [{ id: '', name: S.hostname, online: true }] : []), ...S.nodes.filter(n => n.manage && n.id !== from)];
  if (!targets.length) {
    if (await confirmDialog('No other server', 'Link another MyVirt server first. Then machines can be moved and copied between them.', { okLabel: 'Link a server' })) go('#/servers', '');
    return;
  }
  const first = targets.find(t => t.online) || targets[0];
  const running = guest.state !== 'stopped' && guest.state !== 'crashed';
  const r = await formModal({
    title: `Move or copy ${guest.name}`, wide: true, okLabel: 'Start',
    fields: [
      { name: 'what', label: 'What to do', type: 'select', value: 'move', full: true, options: [{ value: 'move', label: 'Move – afterwards it exists only on the other server' }, { value: 'copy', label: 'Copy – the original stays, the copy gets its own identity' }] },
      { name: 'to', label: 'To server', type: 'select', value: first.id, options: targets.map(t => ({ value: t.id, label: t.name + (t.online ? '' : ' (offline)'), disabled: !t.online })) },
      { name: 'name', label: 'Name there', value: guest.name },
      ...(ct ? [] : [{ name: 'pool', label: 'Storage pool there', type: 'select', value: '', options: [] }]),
      { name: 'network', label: 'Network there', type: 'select', value: '', options: [], hint: 'Only for network cards whose own network does not exist on that server' },
      { name: 'start', label: 'Start it there afterwards', type: 'checkbox', value: running, full: true },
      { name: 'n-move', type: 'info', show: v => v.what === 'move', html: running ? html`<b>${guest.name}</b> is shut down first, so everything is written to disk. If something goes wrong, nothing is deleted and it starts here again.` : 'The original is deleted only after the other server has confirmed that everything arrived.' },
      { name: 'n-copy', type: 'info', show: v => v.what === 'copy', html: running ? 'It keeps running; the copy shows the moment at which copying started.' : 'The copy gets new network addresses (MAC), so both can run at the same time.' },
      { name: 'n-left', type: 'info', html: ct ? 'Snapshots are not transferred.' : 'Snapshots, physical disks and passed-through USB/PCI devices are not transferred.' },
    ],
    onMount: form => {
      const el = n => form.elements.namedItem(n);
      const fill = (sel, options) => setHTML(sel, html`${options.map(o => html`<option value="${o.value}">${o.label}</option>`)}`);
      const load = async () => {
        const to = el('to').value;
        try {
          const [nets, pools] = await Promise.all([networkOptions(to), ct ? [] : GET('/api/storage/pools', to)]);
          if (el('to').value !== to) return;
          fill(el('network'), nets);
          if (!ct) fill(el('pool'), pools.filter(p => p.active && p.name !== 'myvirt-isos').map(p => ({ value: p.name, label: `${p.name} (${fmtBytes(p.available)} free)` })));
        } catch (e) { toast(e.message, 'error'); }
      };
      el('to').addEventListener('change', load);
      load();
    },
    onSubmit: async v => {
      const id = v.to || (S.self || {}).id;
      const x = await POST('/api/transfer', { guest: guest.uuid, node: id, move: v.what === 'move', name: v.name.trim(), start: v.start, network: v.network || 'network:default', ...(ct ? {} : { pool: v.pool }) }, from);
      return { ...x, ...v };
    },
  });
  if (!r) return;
  toast(`${r.what === 'move' ? 'Moving' : 'Copying'} ${guest.name} – progress is shown under Tasks`, 'ok');
  const before = location.hash;
  watchTask(r.task, async t => {
    await refreshVMs(true);
    if (t.status === 'ok' && r.what === 'move' && location.hash === before) location.hash = guestLink({ uuid: guest.uuid, type: guest.type, node: r.to });
  }, from);
}

// =====================================================================
// physical disks (NVMe, SATA/SAS, USB)
// =====================================================================
const diskContent = d => d.content.map(c => (c.fstype || 'partition') + (c.label ? ` "${c.label}"` : '')).join(', ');
const physicalDiskLabel = d => `${d.model || 'Disk'} – ${fmtBytes(d.size)} ${(d.tran || '').toUpperCase()}${d.ssd ? ' SSD' : ''} (${d.name}${d.serial ? ', S/N ' + d.serial : ''})${d.content.length ? ' – contains ' + diskContent(d) : ' – empty'}`;

async function physicalDiskDialog(vm, preset) {
  const [disks, pci] = await Promise.all([GET('/api/host/disks'), GET('/api/host/pci')]);
  const free = disks.filter(d => !d.blocked.length);
  if (!free.length) {
    await modal({ title: 'No disk is free', body: html`<div>These disks cannot be handed to a VM right now:</div><ul>${disks.map(d => html`<li><b>${d.model || d.name}</b> (${d.name}): ${d.blocked.join('; ')}</li>`)}</ul>` });
    return null;
  }
  const byId = id => free.find(d => d.id === id);
  const canPci = v => pci.iommu && byId(v.disk) && byId(v.disk).pci;
  const r = await formModal({
    title: `Physical disk for ${vm.name}`, wide: true, okLabel: 'Attach',
    intro: 'The VM gets the whole disk and works on it directly – fast, and the disk can later be used in another computer. The server itself must not use it at the same time.',
    fields: [
      { name: 'disk', label: 'Disk', type: 'select', value: preset || free[0].id, full: true, options: free.map(d => ({ value: d.id, label: physicalDiskLabel(d) + (d.assigned_to.length ? ` – also assigned to ${d.assigned_to.join(', ')}` : '') })) },
      { name: 'how', label: 'How', type: 'select', value: 'disk', full: true, show: canPci, options: [{ value: 'disk', label: 'As a disk (recommended) – works without special settings' }, { value: 'pci', label: 'As a PCIe device – the VM controls the SSD itself, full speed and SMART values' }] },
      { name: 'bus', label: 'Bus', type: 'select', value: vm.os_type.startsWith('windows') ? 'sata' : 'virtio', options: BUS_OPTIONS, full: true, show: v => !(canPci(v) && v.how === 'pci') },
      { name: 'warn', type: 'info', cls: 'notice warn small', show: v => byId(v.disk) && byId(v.disk).content.length > 0, html: 'This disk is not empty. The VM can read and overwrite everything on it.' },
      { name: 'note', type: 'info', html: 'Snapshots and backups do not include physical disks.' },
    ],
    onSubmit: async v => {
      if (canPci(v) && v.how === 'pci') return { pci: byId(v.disk).pci };
      const x = await POST(`/api/vms/${vm.uuid}/physical-disks`, { disk: v.disk, bus: v.bus });
      toast(x.pending_restart ? 'Saved. The VM sees the disk after it was shut down and started again.' : 'Disk attached', 'ok');
      return x;
    },
  });
  return r && r.pci ? attachPci(vm, pci.devices.find(d => d.address === r.pci) || { address: r.pci, name: '' }) : r;
}

// =====================================================================
// container view
// =====================================================================
async function viewCT(main, alive, uuid, tab) {
  const base = `/api/containers/${uuid}`;
  let ct = await GET(base);
  if (!alive()) return;
  let range = '1h';
  const tabs = [['summary', 'Summary'], ['terminal', 'Terminal'], ['resources', 'Resources'], ['snapshots', 'Snapshots'], ['backups', 'Backups'], ['firewall', 'Firewall']];
  setHTML(main, html`
    <div class="page-head"><h1 id="ct-title"></h1><div class="actions" id="ct-actions"></div></div>
    <div class="tabs">${tabs.map(([k, l]) => html`<a href="${link(`#/ct/${uuid}/${k}`)}" class="${k === tab ? 'active' : ''}">${l}</a>`)}</div>
    <div id="ct-tab"></div>`);
  const body = $('#ct-tab');
  const running = () => ct.state === 'running';

  function header() {
    setHTML($('#ct-title'), html`${icon('box')} ${ct.name} ${badge(ct.state)}`);
    const st = ct.state;
    setHTML($('#ct-actions'), html`
      ${st === 'stopped' || st === 'crashed' ? html`<button class="ok" data-power="start">${icon('play')} Start</button>` : ''}
      ${st === 'running' ? html`<button data-power="shutdown">${icon('power')} Shut down</button><button data-power="reboot">${icon('refresh')} Restart</button><button data-power="pause">${icon('pause')} Pause</button>` : ''}
      ${st === 'paused' ? html`<button class="ok" data-power="resume">${icon('play')} Resume</button>` : ''}
      ${st !== 'stopped' ? html`<button class="danger" data-power="stop">${icon('stop')} Stop</button>` : ''}
      <button data-act="open-terminal" ${raw(st === 'running' ? '' : 'disabled')}>${icon('external')} Terminal</button>
      <div class="menu"><button class="icon" data-act="more" title="More">${icon('more')}</button>
        <div class="menu-list" id="ct-more" hidden>
          <button data-act="clone">${icon('copy')} Clone…</button>
          <button data-act="move">${icon('move')} Move or copy to a server…</button>
          <button data-act="delete" class="danger">${icon('trash')} Delete…</button></div></div>`);
  }
  async function reload() {
    ct = await GET(base);
    if (alive()) header();
  }
  const cards = () => {
    const s = ct.stats || {}, on = running();
    return html`
      <div class="card stat"><div class="label">Status</div><div class="value" style="font-size:20px">${badge(ct.state)}</div><div class="sub">${ct.autostart ? 'Starts at boot' : 'Manual start'}</div></div>
      <div class="card stat"><div class="label">Uptime</div><div class="value">${on ? fmtDur(ct.uptime) : '–'}</div><div class="sub">${on ? `${ct.processes || 0} processes` : 'not running'}</div></div>
      <div class="card stat"><div class="label">CPU</div><div class="value">${on ? fmtPct(s.cpu) : '–'}</div><div class="sub">up to ${ct.vcpus} CPU${ct.vcpus > 1 ? 's' : ''}</div></div>
      <div class="card stat"><div class="label">Memory</div><div class="value">${on && s.mem_total ? fmtBytes(s.mem_used, 0) : '–'}</div><div class="sub">limit ${fmtMiB(ct.memory_mb)}</div></div>`;
  };
  async function loadCharts() {
    const rows = await GET(`/api/metrics/vm/${uuid}?range=${range}`);
    if (!alive() || tab !== 'summary') return;
    setHTML($('#ct-range'), rangeButtons(range));
    drawMetricCharts('c', rows);
  }
  const TAB = {
    summary: async () => {
      setHTML(body, html`<div class="stack"><div class="grid cols-4" id="ct-cards">${cards()}</div>
        <div class="grid cols-2">
          <div class="card"><div class="card-head"><h3>Details</h3></div><div class="card-body"><dl class="kv">
            <dt>System</dt><dd>${ct.os || '–'}<div class="muted small">${ct.image}</div></dd>
            <dt>Disk</dt><dd>${ct.disk_used !== null && ct.disk_used !== undefined ? fmtBytes(ct.disk_used) + ' used' : ''}${ct.disk_gb ? ` of ${ct.disk_gb} GiB` : ''}</dd>
            <dt>Network</dt><dd>${ct.nics.length ? ct.nics.map(n => html`<div>${n.dev} → ${n.source} <span class="mono">${n.ips.join(', ')}</span></div>`) : '–'}</dd>
            <dt>Snapshots</dt><dd>${ct.snapshots || 'none'}</dd>
            <dt>UUID</dt><dd class="mono small">${ct.uuid}</dd></dl></div></div>
          <div class="card"><div class="card-head"><h3>Notes</h3><button class="sm" data-act="notes">Edit</button></div>
            <div class="card-body">${ct.description ? html`<div style="white-space:pre-wrap">${ct.description}</div>` : html`<span class="muted">No notes.</span>`}</div></div></div>
        <div class="row"><h2 class="grow">Performance</h2><span id="ct-range"></span></div>
        <div class="grid cols-2">${chartCard('c-cpu', 'CPU usage')}${chartCard('c-mem', 'Memory usage')}${chartCard('c-net', 'Network traffic')}</div></div>`);
      await loadCharts();
    },
    terminal: () => setHTML(body, running()
      ? html`<iframe class="console-frame" src="/terminal?ct=${encodeURIComponent(uuid)}&node=${S.node}" title="Terminal" allow="clipboard-read; clipboard-write"></iframe>`
      : html`<div class="notice">The container is not running. <button class="ok" data-power="start">${icon('play')} Start</button></div>`),
    resources: () => {
      const row = (label, value, actions = '') => html`<tr><td class="nowrap"><b>${label}</b></td><td>${value}</td><td class="actions">${actions}</td></tr>`;
      const edit = html`<button class="sm" data-act="edit">Edit</button>`;
      setHTML(body, html`<div class="card"><div class="card-head"><h3>Resources and options</h3><button class="sm" data-act="add-nic">${icon('plus')} Network</button></div>
        <div class="card-body flush table-wrap"><table class="tbl"><tbody>
          ${row('Name', ct.name, edit)}
          ${row('CPU', `up to ${ct.vcpus}`, edit)}
          ${row('Memory', `limit ${fmtMiB(ct.memory_mb)}`, edit)}
          ${row('Disk', ct.disk_gb ? `limit ${ct.disk_gb} GiB` : 'no limit', edit)}
          ${row('Start at boot', ct.autostart ? 'yes' : 'no', edit)}
          ${row('Nesting (systemd, Docker, Podman)', ct.nesting ? 'allowed' : 'not allowed', edit)}
          ${ct.nics.map(n => row(`Network (${n.dev})`, html`${n.source} <span class="mono muted small">${n.mac}</span> <span class="mono">${n.ips.join(', ')}</span>`,
            html`<button class="sm" data-act="nic" data-dev="${n.dev}" data-net="${n.network ? 'network:' + n.network : 'bridge:' + n.bridge}">Change network</button> <button class="sm danger" data-act="nic-del" data-dev="${n.dev}">Remove</button>`))}
        </tbody></table></div><div class="card-body muted small">The limits always apply, even though some programs inside show the size of the whole server: <code>lscpu</code> counts all its CPUs (<code>nproc</code> shows the real number) and <code>df</code> shows the storage of all containers.</div></div>`);
    },
    snapshots: () => tabSnapshots(body, alive, ct, base, () => { reload(); refreshVMs(); }),
    backups: () => tabGuestBackups(body, alive, ct),
    firewall: () => tabFirewall(body, alive, ct),
  };
  const render = () => (TAB[tab] || TAB.summary)();
  const after = async r => { if (r) { await reload(); if (alive()) render(); refreshVMs(); } };

  async function action(act, el) {
    const more = $('#ct-more');
    if (act === 'more') { more.hidden = !more.hidden; return; }
    more.hidden = true;
    switch (act) {
      case 'open-terminal': window.open(`/terminal?ct=${encodeURIComponent(uuid)}&node=${S.node}`, 'terminal-' + uuid, 'width=1000,height=680'); return;
      case 'move': return moveDialog(ct);
      case 'notes': return after(await formModal({ title: 'Notes', wide: true, fields: [{ name: 'description', label: 'Notes', type: 'textarea', rows: 6, value: ct.description, full: true }], onSubmit: v => PUT(`${base}/config`, v) }));
      case 'edit': return after(await formModal({
        title: `Change ${ct.name}`, wide: true, intro: 'CPU, memory and disk limits take effect at once.',
        fields: [
          { name: 'name', label: 'Name', value: ct.name, hint: ct.state === 'stopped' ? '' : 'Renaming requires the container to be stopped' },
          { name: 'vcpus', label: 'CPUs', type: 'number', value: ct.vcpus, min: 1, max: 512 },
          { name: 'memory_mb', label: 'Memory limit (MiB)', type: 'number', value: ct.memory_mb, min: 64, step: 64 },
          { name: 'disk_gb', label: 'Disk limit (GiB)', type: 'number', value: ct.disk_gb || '', min: 1 },
          { name: 'autostart', label: 'Start at boot', type: 'checkbox', value: ct.autostart, full: true },
          { name: 'nesting', label: 'Allow nesting – most systems need it for their network, also for Docker or Podman', type: 'checkbox', value: ct.nesting, full: true }],
        onSubmit: v => PUT(`${base}/config`, v).then(r => { toast('Saved', 'ok'); return showNote(r); }),
      }));
      case 'add-nic': case 'nic': {
        const dev = el.dataset.dev;
        return after(await formModal({
          title: dev ? `Network of ${dev}` : 'Add network card',
          fields: [{ name: 'network', label: 'Connect to', type: 'select', value: el.dataset.net || '', options: await networkOptions(), full: true }],
          onSubmit: v => (dev ? PUT(`${base}/nics/${dev}`, v) : POST(`${base}/nics`, v)).then(r => { toast('Saved', 'ok'); return showNote(r); }),
        }));
      }
      case 'nic-del':
        if (!(await confirmDialog('Remove network card', html`Remove <b>${el.dataset.dev}</b> from ${ct.name}?`, { okLabel: 'Remove', danger: true }))) return;
        return after(await run(() => DEL(`${base}/nics/${el.dataset.dev}`), 'Removed'));
      case 'clone': {
        const r = await formModal({ title: `Clone ${ct.name}`, okLabel: 'Clone', intro: 'A full copy with its own addresses. The container may keep running.', fields: [{ name: 'name', label: 'Name of the copy', value: ct.name + '-clone', full: true }], onSubmit: v => POST(`${base}/clone`, v) });
        if (r) { toast('Cloning started – see Tasks for progress', 'ok'); watchTask(r.task, () => refreshVMs(true)); }
        return;
      }
      case 'delete': {
        const r = await formModal({
          title: `Delete ${ct.name}`, okLabel: 'Delete container', danger: true,
          intro: html`This removes the container with all its files and snapshots${ct.state !== 'stopped' ? html` <b>and stops it immediately</b>` : ''}. Backups are kept. Type the name to confirm.`,
          fields: [{ name: 'confirm', label: 'Name', value: '', full: true }],
          onSubmit: v => { if (v.confirm !== ct.name) throw new Error('The name does not match'); return DEL(base); },
        });
        if (r) { toast(`${ct.name} deleted`, 'ok'); await refreshVMs(); go('#/'); }
      }
    }
  }
  async function power(act) {
    if (act === 'stop' && !(await confirmDialog('Force stop', html`Stop <b>${ct.name}</b> at once? Programs in it cannot finish their work. Use <b>Shut down</b> for a clean stop.`, { okLabel: 'Force stop', danger: true }))) return;
    const msgs = { start: 'Started', shutdown: 'Shutting down', reboot: 'Restarting', stop: 'Stopped', pause: 'Paused', resume: 'Resumed' };
    const r = await run(() => POST(`${base}/power/${act}`), `${msgs[act]} ${ct.name}`);
    if (r) { await reload(); refreshVMs(); if (alive() && ['summary', 'terminal', 'snapshots'].includes(tab)) render(); }
  }
  main.onclick = e => {
    const more = $('#ct-more');
    if (more && !e.target.closest('.menu')) more.hidden = true;
    const p = e.target.closest('[data-power]'), r = e.target.closest('[data-range]'), a = e.target.closest('[data-act]');
    if (p) return power(p.dataset.power);
    if (r) { range = r.dataset.range; loadCharts(); return; }
    if (a) { e.stopPropagation(); action(a.dataset.act, a); }
  };
  header();
  await render();
  every(5000, async () => {
    const before = ct.state;
    await reload();
    const c = $('#ct-cards');
    if (tab === 'summary' && c) setHTML(c, cards());
    if (tab === 'terminal' && before !== ct.state) render();
  });
  every(30000, () => { if (tab === 'summary') loadCharts().catch(() => {}); });
}
