'use strict';
/* MyVirt web UI – backups: jobs, stored backups, targets. */

const DAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
const TARGET_LABEL = { smb: 'Network drive (SMB)', drive: 'Connected drive', folder: 'Folder' };
const targetPlace = t => ({ smb: t.share, drive: `${t.label || t.uuid}${t.subdir ? ' / ' + t.subdir : ''}`, folder: t.path }[t.type]);
const plural = (n, one, many = one + 's') => `${n} ${n === 1 ? one : many}`;

function scheduleText(s) {
  if (s.kind === 'manual') return 'only by hand';
  if (s.kind === 'hours') return s.every === 24 ? `daily at ${s.time}` : s.every === 1 ? 'every hour' : `every ${s.every} hours`;
  if (s.kind === 'month') return `monthly on day ${s.day} at ${s.time}`;
  return (s.days.length === 7 ? 'daily' : [...s.days].sort().map(d => DAYS[d]).join(', ')) + ` at ${s.time}`;
}
function keepText(k) {
  const parts = [k.last && `the newest ${k.last}`, k.days && `everything of ${plural(k.days, 'day')}`, k.daily && `${k.daily} daily`, k.weekly && `${k.weekly} weekly`, k.monthly && `${k.monthly} monthly`].filter(Boolean);
  return parts.length ? parts.join(', ') : 'all';
}
const fmtWhen = ts => new Date(ts * 1000).toLocaleString([], { weekday: 'short', day: '2-digit', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' });

// =====================================================================
// dialogs
// =====================================================================
async function targetDialog(t) {
  const drives = await GET('/api/backups/drives');
  const known = t && t.type === 'drive' && !drives.some(d => d.uuid === t.uuid) ? [{ value: t.uuid, label: `${t.uuid} (not connected)` }] : [];
  const r = await formModal({
    title: t ? `Settings of ${t.name}` : 'Add backup target', wide: true, okLabel: 'Test and save',
    fields: [
      { name: 'type', label: 'Where to', type: 'select', value: t ? t.type : 'smb', options: opts(TARGET_LABEL) },
      { name: 'name', label: 'Name', value: t ? t.name : '', placeholder: 'e.g. NAS' },
      { name: 'share', label: 'Share', value: t && t.share || '', placeholder: '//192.168.1.5/backups', full: true, hint: '//server/share or //server/share/folder', show: v => v.type === 'smb' },
      { name: 'username', label: 'User name', value: t && t.username || '', hint: 'Empty: as a guest', show: v => v.type === 'smb' },
      { name: 'password', label: 'Password', type: 'password', value: '', placeholder: t && t.type === 'smb' ? 'unchanged' : '', hint: 'Stored so that only root on this server can read it', show: v => v.type === 'smb' },
      { name: 'domain', label: 'Domain (optional)', value: t && t.domain || '', show: v => v.type === 'smb' },
      { name: 'encrypt', label: 'Encrypt the transfer (SMB 3)', type: 'checkbox', value: t ? !!t.encrypt : false, show: v => v.type === 'smb' },
      { name: 'uuid', label: 'Drive', type: 'select', value: t && t.uuid || '', full: true, show: v => v.type === 'drive',
        options: [...known, ...drives.map(d => ({ value: d.uuid, label: `${d.disk}${d.label ? ` "${d.label}"` : ''} – ${fmtBytes(d.size)}, ${d.fstype}${d.usb ? ', USB' : ''} (${d.name})` })), ...(known.length || drives.length ? [] : [{ value: '', label: 'No drive with a file system found' }])] },
      { name: 'subdir', label: 'Folder on the drive (optional)', value: t && t.subdir || '', full: true, show: v => v.type === 'drive', hint: 'The drive is connected only while a backup is running, so it can be unplugged in between. Nothing on it is deleted.' },
      { name: 'path', label: 'Folder', value: t && t.path || '', placeholder: '/mnt/backup', full: true, show: v => v.type === 'folder', hint: 'A folder on this server. On the same disk as the machines it does not help when that disk fails.' },
    ],
    onSubmit: async v => {
      if (v.type === 'drive' && !v.uuid) throw new Error('Connect a drive with a file system first');
      const b = { ...v, password: t && v.password === '' ? null : v.password };
      return t ? PUT(`/api/backups/targets/${t.id}`, b) : POST('/api/backups/targets', b);
    },
  });
  if (r) toast(`Saved – ${fmtBytes(r.free)} free`, 'ok');
  return r;
}

async function jobDialog(targets, guests, j) {
  const s = j ? j.schedule : { kind: 'days', days: [0, 1, 2, 3, 4, 5, 6], time: '02:00', every: 6, day: 1 };
  const k = j ? j.keep : { last: 0, days: 0, daily: 7, weekly: 4, monthly: 0 };
  const known = new Set(guests.map(g => g.id));
  const list = guests.map(g => ({ value: g.id, label: g.name + (g.type === 'ct' ? ' (container)' : '') }));
  const number = (name, label, hint) => ({ name, label, type: 'number', min: 0, value: k[name], hint });
  return formModal({
    title: j ? `Change ${j.name}` : 'Create backup job', wide: true, okLabel: j ? 'Save' : 'Create',
    fields: [
      { name: 'name', label: 'Name', value: j ? j.name : 'Nightly backup' },
      { name: 'target', label: 'Where to', type: 'select', value: j ? j.target : targets[0].id, options: targets.map(t => ({ value: t.id, label: t.name })) },
      { name: 'which', label: 'What', type: 'select', value: !j || j.all_guests ? 'all' : 'some', full: true, options: [{ value: 'all', label: 'All machines, including future ones' }, { value: 'some', label: 'Only the selected machines' }] },
      { name: 'skip', label: 'Leave out', type: 'multi', inline: true, value: j && j.all_guests ? j.guests : [], options: list, show: v => v.which === 'all' },
      { name: 'pick', label: 'Machines', type: 'multi', inline: true, value: j && !j.all_guests ? j.guests : [], options: list, show: v => v.which === 'some' },
      { name: 'kind', label: 'When', type: 'select', value: s.kind, options: [{ value: 'days', label: 'On certain days' }, { value: 'hours', label: 'Several times a day' }, { value: 'month', label: 'Once a month' }, { value: 'manual', label: 'Only by hand' }] },
      { name: 'time', label: 'Time', type: 'time', value: s.time, show: v => v.kind !== 'manual', hint: 'If the server is off at that time, the backup is made after it starts' },
      { name: 'days', label: 'Days', type: 'multi', inline: true, value: s.days, options: DAYS.map((label, value) => ({ value, label })), show: v => v.kind === 'days' },
      { name: 'every', label: 'Every', type: 'select', value: s.every, options: [1, 2, 3, 4, 6, 8, 12, 24].map(h => ({ value: h, label: plural(h, 'hour') })), show: v => v.kind === 'hours' },
      { name: 'day', label: 'Day of the month', type: 'number', min: 1, max: 31, value: s.day, show: v => v.kind === 'month' },
      { type: 'info', cls: '', html: html`<b>How many backups to keep</b><div class="muted small">For each machine. A backup is kept as long as one of these rules wants it; 0 switches a rule off. With only zeros nothing is ever deleted. Protected backups and the newest one always stay.</div>` },
      number('daily', 'Days', 'the last backup of each day'), number('weekly', 'Weeks', 'the last backup of each week'), number('monthly', 'Months', 'the last backup of each month'),
      number('last', 'Newest backups', 'no matter how old'), number('keepdays', 'All of the last … days', 'every single backup'),
      { name: 'compress', label: 'Compress', type: 'checkbox', value: j ? j.compress : true, hint: 'Smaller, a little slower' },
      { name: 'verify', label: 'Check each backup after writing', type: 'checkbox', value: j ? j.verify : false, hint: 'Reads everything again, takes about twice as long' },
      { name: 'freeze', label: 'Pause writing inside the machine for a moment', type: 'checkbox', value: j ? j.freeze : true, hint: 'Cleaner backups of running VMs; needs the QEMU guest agent in the VM' },
      { name: 'enabled', label: 'Job is active', type: 'checkbox', value: j ? j.enabled : true },
    ].map(f => (f.name === 'keepdays' ? { ...f, value: k.days } : f)),
    onSubmit: v => {
      const all = v.which === 'all';
      const n = x => x || 0;
      const b = {
        name: v.name.trim(), target: v.target, all_guests: all, guests: (all ? v.skip : v.pick).filter(g => known.has(g)),
        schedule: { kind: v.kind, days: v.days.map(Number), time: v.time || '02:00', every: +v.every, day: v.day || 1 },
        keep: { last: n(v.last), days: n(v.keepdays), daily: n(v.daily), weekly: n(v.weekly), monthly: n(v.monthly) },
        compress: v.compress, verify: v.verify, freeze: v.freeze, enabled: v.enabled,
      };
      return (j ? PUT(`/api/backups/jobs/${j.id}`, b) : POST('/api/backups/jobs', b)).then(r => { toast('Backup job saved', 'ok'); return r; });
    },
  });
}

async function backupNowDialog(guest, targets, done) {
  const r = await formModal({
    title: `Back up ${guest.name}`, okLabel: 'Back up now',
    fields: [
      { name: 'target', label: 'Where to', type: 'select', value: targets[0].id, full: true, options: targets.map(t => ({ value: t.id, label: t.name })) },
      { name: 'note', label: 'Note (optional)', value: '', full: true, placeholder: 'e.g. before the upgrade' },
      { name: 'verify', label: 'Check the backup after writing', type: 'checkbox', value: false, full: true },
      { type: 'info', html: 'Backups made by hand are never deleted automatically.' },
    ],
    onSubmit: v => POST('/api/backups/run', { guest: guest.uuid || guest.id, ...v }),
  });
  if (!r) return;
  toast('Backup started – see Tasks for progress', 'ok');
  watchTask(r.task, done);
}

async function restoreDialog(b, done) {
  const ct = b.kind === 'ct';
  const [guests, nets, pools] = await Promise.all([GET('/api/backups/guests'), networkOptions(), ct ? [] : GET('/api/storage/pools')]);
  const cur = guests.find(g => g.id === b.guest_id);
  const free = pools.filter(p => p.active && p.name !== 'myvirt-isos');
  const r = await formModal({
    title: `Restore ${b.name}`, wide: true, okLabel: 'Restore',
    intro: html`State of <b>${fmtWhen(b.ts)}</b>, ${fmtBytes(b.size)}${b.host ? `, made on ${b.host}` : ''}.`,
    fields: [
      { name: 'mode', label: 'How', type: 'select', value: 'new', full: true, options: [
        { value: 'new', label: 'As a new machine next to the present one' },
        { value: 'replace', label: cur ? `Replace ${cur.name}` : 'With its old identity (the machine does not exist any more)' }] },
      { name: 'w', type: 'info', cls: 'notice warn small', show: v => v.mode === 'replace' && !!cur, html: html`All data of <b>${cur ? cur.name : ''}</b> is replaced by the backup, and its snapshots are lost.${cur && cur.running ? html` <b>Shut it down first.</b>` : ''}` },
      { name: 'name', label: 'Name', value: cur ? `${b.name}-restored` : b.name, show: v => v.mode === 'new' },
      ...(ct ? [] : [{ name: 'pool', label: 'Storage pool', type: 'select', value: (free.find(p => p.name === 'myvirt-images') || free[0] || {}).name, options: free.map(p => ({ value: p.name, label: `${p.name} (${fmtBytes(p.available)} free)` })) }]),
      { name: 'network', label: 'Network', type: 'select', value: '', options: [{ value: '', label: 'As in the backup' }, ...nets], full: ct },
      { name: 'start', label: 'Start it afterwards', type: 'checkbox', value: false, full: true },
      ...((b.skipped || []).length ? [{ type: 'info', html: `Not in the backup: ${b.skipped.join(', ')}.` }] : []),
    ],
    onSubmit: v => POST('/api/backups/items/restore', { target: b.target, backup: b.id, ...v, name: v.mode === 'new' ? v.name : '' }),
  });
  if (!r) return;
  toast('Restore started – see Tasks for progress', 'ok');
  watchTask(r.task, () => { refreshVMs(true); if (done) done(); });
}

// =====================================================================
// table of stored backups (list items need `target`)
// =====================================================================
function backupTable(list, { machine = false, target = false } = {}) {
  return html`<table class="tbl"><thead><tr><th>Date</th>${machine ? html`<th>Machine</th>` : ''}${target ? html`<th>Target</th>` : ''}<th>Size</th><th>Made by</th><th></th></tr></thead><tbody>
    ${list.map((b, i) => html`<tr><td class="nowrap" title="${fmtAgo(b.ts)}">${fmtWhen(b.ts)} ${b.protected ? html`<span title="Protected: is not deleted automatically">${icon('lock')}</span>` : ''}</td>
      ${machine ? html`<td><b>${b.name}</b>${b.kind === 'ct' ? html` <span class="muted small">container</span>` : ''}</td>` : ''}${target ? html`<td>${b.target_name}</td>` : ''}
      <td class="nowrap">${fmtBytes(b.size)}${b.verified ? html` <span class="badge ok" title="Was compared with the original after writing">checked</span>` : ''}</td>
      <td class="small">${b.job_name || 'by hand'}${b.note ? html`<div class="muted">${b.note}</div>` : ''}${(b.skipped || []).length ? html`<div class="muted">without ${b.skipped.join(', ')}</div>` : ''}</td>
      <td class="actions"><button class="sm" data-bak="restore" data-i="${i}">Restore…</button> <button class="sm" data-bak="protect" data-i="${i}">${b.protected ? 'Unprotect' : 'Protect'}</button>
        <button class="sm danger" data-bak="delete" data-i="${i}" ${raw(b.protected ? 'disabled title="Protected"' : '')}>Delete</button></td></tr>`)}</tbody></table>`;
}
async function backupClick(btn, list, load) {
  const b = list[+btn.dataset.i], ref = { target: b.target, backup: b.id };
  if (btn.dataset.bak === 'restore') return restoreDialog(b, load);
  if (btn.dataset.bak === 'protect') await run(() => POST('/api/backups/items/protect', { ...ref, protected: !b.protected }), b.protected ? 'No longer protected' : 'Protected from automatic deletion');
  else if (await confirmDialog('Delete backup', html`Delete the backup of <b>${b.name}</b> from ${fmtWhen(b.ts)}?`, { okLabel: 'Delete', danger: true })) await run(() => POST('/api/backups/items/delete', ref), 'Backup deleted');
  else return;
  return load();
}

// =====================================================================
// Backups tab of a machine
// =====================================================================
async function tabGuestBackups(body, alive, guest) {
  let targets, jobs, list;
  setHTML(body, html`<div class="muted">Loading… a drive or share may have to be connected first.</div>`);
  async function load() {
    const [t, j, r] = await Promise.all([GET('/api/backups/targets'), GET('/api/backups/jobs'), GET(`/api/backups/guest/${guest.uuid}`)]);
    if (!alive()) return;
    targets = t; list = r.backups;
    jobs = j.filter(x => x.all_guests !== x.guests.includes(guest.uuid));
    setHTML(body, html`<div class="stack">
      ${r.errors.map(e => html`<div class="notice warn small">${e}</div>`)}
      <div class="card"><div class="card-head"><h3>Backups of ${guest.name}</h3><button class="sm primary" data-act="backup-now" ${raw(t.length ? '' : 'disabled')}>${icon('archive')} Back up now</button></div>
        ${list.length ? html`<div class="card-body flush table-wrap">${backupTable(list, { target: true })}</div>` : html`<div class="empty">${t.length ? 'No backup yet' : html`First choose where backups go: <a href="${link('#/backups')}">add a backup target</a>`}</div>`}
        <div class="card-body muted small">${jobs.length ? html`Backed up automatically by ${jobs.map((x, i) => html`${i ? ', ' : ''}<b>${x.name}</b> (${scheduleText(x.schedule)}${x.enabled ? '' : ', switched off'})`)}.` : html`Not part of any backup job. Jobs are set up under <a href="${link('#/backups')}">Backups</a>.`}</div></div></div>`);
  }
  body.onclick = e => {
    const b = e.target.closest('[data-bak]');
    if (b) return backupClick(b, list, load);
    if (e.target.closest('[data-act=backup-now]')) { e.stopPropagation(); backupNowDialog(guest, targets, () => { if (alive()) load().catch(() => {}); }); }
  };
  await load();
}

// =====================================================================
// Backups page
// =====================================================================
async function viewBackups(main, alive) {
  let targets = [], jobs = [], guests = [], shown = null, stored = null, filter = '';
  setHTML(main, html`<div class="page-head"><h1>Backups</h1><div class="actions"><button data-act="now">${icon('archive')} Back up now</button><button class="primary" data-act="job-add">${icon('plus')} Create job</button></div></div>
    <div class="stack"><div id="b-jobs"></div><div id="b-items"></div><div id="b-targets"></div></div>`);

  const lastRun = j => {
    if (j.running) return html`<span class="badge warn">running</span>`;
    if (!j.last || !j.last.finished) return html`<span class="muted">never</span>`;
    return html`${j.last.ok ? html`<span class="badge ok">ok</span>` : html`<span class="badge bad" title="${(j.last.errors || []).join('\n')}">errors</span>`} <span class="small" title="${fmtTime(j.last.finished)}">${fmtAgo(j.last.finished)}</span>
      ${j.last.ok ? '' : html`<div class="small muted">${(j.last.errors || [])[0]}</div>`}`;
  };
  function drawJobs() {
    const locked = raw(targets.length ? '' : 'disabled');
    $('[data-act=now]', main).disabled = $('[data-act=job-add]', main).disabled = !targets.length;
    setHTML($('#b-jobs'), html`<div class="card"><div class="card-head"><h3>Automatic backups</h3></div>${jobs.length ? html`<div class="card-body flush table-wrap"><table class="tbl"><thead><tr><th>Job</th><th>When</th><th>Machines</th><th>Keeps</th><th>Last run</th><th></th></tr></thead><tbody>
      ${jobs.map((j, i) => html`<tr class="${j.enabled ? '' : 'off'}"><td><b>${j.name}</b><div class="muted small">to ${j.target_name}</div></td>
        <td>${scheduleText(j.schedule)}<div class="muted small">${!j.enabled ? 'switched off' : j.next ? `next: ${fmtWhen(j.next)}` : ''}</div></td>
        <td class="small">${j.all_guests ? `all${j.guests.length ? ` except ${j.guests.length}` : ''} (${j.machines.length})` : j.machines.join(', ')}${j.missing && !j.all_guests ? html`<div class="muted">${j.missing} no longer exist</div>` : ''}</td>
        <td class="small">${keepText(j.keep)}</td><td>${lastRun(j)}</td>
        <td class="actions"><button class="sm" data-act="job-run" data-i="${i}" ${raw(j.running ? 'disabled' : '')}>Run now</button> <button class="sm" data-act="job-edit" data-i="${i}">Edit</button> <button class="sm danger" data-act="job-del" data-i="${i}">Delete</button></td></tr>`)}
      </tbody></table></div>` : html`<div class="empty">${targets.length ? html`No machine is backed up automatically yet. <div style="margin-top:12px"><button class="primary" data-act="job-add">${icon('plus')} Create job</button></div>`
        : html`Backups are full copies of your machines on another drive or on a NAS. Start by choosing where they go. <div style="margin-top:12px"><button class="primary" data-act="t-add">${icon('plus')} Add backup target</button></div>`}</div>`}</div>`);
  }
  function drawTargets() {
    setHTML($('#b-targets'), html`<div class="card"><div class="card-head"><h3>Backup targets</h3><button class="sm" data-act="t-add">${icon('plus')} Add target</button></div>${targets.length ? html`<div class="card-body flush table-wrap"><table class="tbl"><thead><tr><th>Name</th><th>Type</th><th>Place</th><th>Used by</th><th></th></tr></thead><tbody>
      ${targets.map((t, i) => html`<tr><td><b>${t.name}</b></td><td>${TARGET_LABEL[t.type]}</td><td class="mono small">${targetPlace(t)}</td><td class="small">${t.jobs.join(', ') || html`<span class="muted">–</span>`}</td>
        <td class="actions"><button class="sm" data-act="t-edit" data-i="${i}">Edit</button> <button class="sm danger" data-act="t-del" data-i="${i}">Remove</button></td></tr>`)}</tbody></table></div>` : html`<div class="card-body muted">None</div>`}</div>`);
  }
  function drawItems() {
    const box = $('#b-items');
    box.hidden = !targets.length;
    if (!targets.length) return setHTML(box, '');
    const all = stored ? stored.backups.map(b => ({ ...b, target: shown })) : [];
    const names = [...new Map(all.map(b => [b.guest_id, b.name])).entries()].sort((a, b) => a[1].localeCompare(b[1]));
    if (filter && !names.some(n => n[0] === filter)) filter = '';
    main._list = all.filter(b => !filter || b.guest_id === filter);
    setHTML(box, html`<div class="card"><div class="card-head" style="flex-wrap:wrap"><h3>Stored backups</h3>
        ${names.length > 1 ? html`<select data-sel="guest" style="width:auto"><option value="">All machines</option>${names.map(([id, n]) => html`<option value="${id}" ${raw(id === filter ? 'selected' : '')}>${n}</option>`)}</select>` : ''}
        ${targets.length > 1 ? html`<select data-sel="target" style="width:auto">${targets.map(t => html`<option value="${t.id}" ${raw(t.id === shown ? 'selected' : '')}>${t.name}</option>`)}</select>` : ''}
        <button class="sm" data-act="reload">${icon('refresh')} Refresh</button></div>
      ${!stored ? html`<div class="empty">Reading the backup target…</div>` : stored.error ? html`<div class="card-body"><div class="notice bad small">${stored.error}</div></div>`
        : main._list.length ? html`<div class="card-body flush table-wrap">${backupTable(main._list, { machine: true })}</div>` : html`<div class="empty">No backups on this target yet</div>`}
      ${stored && stored.total ? html`<div class="card-body">${usageBar(stored.total - stored.free, stored.total)}</div>` : ''}</div>`);
  }
  async function loadItems(refresh) {
    if (!alive()) return;
    if (!targets.some(t => t.id === shown)) shown = targets.length ? targets[0].id : null;
    const want = shown;
    if (refresh !== 'quiet') { stored = null; drawItems(); }
    if (!want) return;
    let r;
    try { r = await GET(`/api/backups/items?target=${want}${refresh === true ? '&refresh=true' : ''}`); } catch (e) { r = { error: e.message, backups: [] }; }
    if (alive() && want === shown) { stored = r; drawItems(); }
  }
  async function load() {
    const [t, j, g] = await Promise.all([GET('/api/backups/targets'), GET('/api/backups/jobs'), GET('/api/backups/guests')]);
    if (!alive()) return;
    targets = t; jobs = j; guests = g;
    drawJobs(); drawTargets();
  }
  const reload = async () => { await load(); await loadItems('quiet'); };

  main.onchange = e => {
    const s = e.target.dataset.sel;
    if (s === 'guest') { filter = e.target.value; drawItems(); }
    if (s === 'target') { shown = e.target.value; loadItems(); }
  };
  main.onclick = async e => {
    const b = e.target.closest('[data-bak]');
    if (b) return backupClick(b, main._list, () => loadItems('quiet'));
    const a = e.target.closest('[data-act]');
    if (!a) return;
    const j = jobs[+a.dataset.i], t = targets[+a.dataset.i];
    switch (a.dataset.act) {
      case 'reload': return loadItems(true);
      case 't-add': if (await targetDialog()) { await load(); loadItems(); } return;
      case 't-edit': if (await targetDialog(t)) { await load(); loadItems(); } return;
      case 't-del':
        if (await confirmDialog('Remove target', html`Remove <b>${t.name}</b> from MyVirt? The backups on it are kept and appear again when you add it again.`, { okLabel: 'Remove', danger: true }) && await run(() => DEL(`/api/backups/targets/${t.id}`))) { await load(); loadItems(); }
        return;
      case 'job-add': if (await jobDialog(targets, guests)) load(); return;
      case 'job-edit': if (await jobDialog(targets, guests, j)) load(); return;
      case 'job-del':
        if (await confirmDialog('Delete job', html`Delete the job <b>${j.name}</b>? Its backups are kept.`, { okLabel: 'Delete', danger: true })) { await run(() => DEL(`/api/backups/jobs/${j.id}`)); load(); }
        return;
      case 'job-run': {
        const r = await run(() => POST(`/api/backups/jobs/${j.id}/run`), 'Backup started – see Tasks for progress');
        if (r) { load(); watchTask(r.task, () => { if (alive()) reload().catch(() => {}); }); }
        return;
      }
      case 'now': {
        if (!guests.length) return toast('There is no machine yet', 'error');
        const id = await formModal({ title: 'Back up now', okLabel: 'Next', fields: [{ name: 'g', label: 'Machine', type: 'select', full: true, value: guests[0].id, options: guests.map(g => ({ value: g.id, label: g.name })) }], onSubmit: v => v.g });
        if (id) backupNowDialog(guests.find(g => g.id === id), targets, () => { if (alive()) reload().catch(() => {}); });
      }
    }
  };
  await load();
  loadItems();
  every(10000, load);
}
