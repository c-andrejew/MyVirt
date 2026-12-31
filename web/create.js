'use strict';
/* MyVirt web UI – the "Create" dialog for virtual machines and containers. */

async function createWizard(node = S.node) {
  const w = {
    type: 'vm', node, name: '', description: '', os_type: 'linux', iso: '', driver_iso: '', firmware: 'bios',
    disk_mode: 'new', disk_gb: 32, disk_pool: 'myvirt-images', disk_bus: 'virtio', existing_disk: '', physical_disk: '',
    vcpus: 2, memory_mb: 2048, network: '', nic_model: 'virtio', autostart: false, start: true,
    ct_os: 'Ubuntu', image: '', password: '', ssh_key: '', nesting: false, ct_vcpus: 1, ct_memory: 512, ct_disk: 8,
    app_openssh: false, app_wireguard: false, app_htop: false, app_nano: false, root_login: false,
  };
  const APPS = { openssh: 'OpenSSH server', wireguard: 'WireGuard', htop: 'htop', nano: 'nano' };
  // what the server can install in this image; linked servers with MyVirt 2.2 say "true", older ones nothing
  const offered = () => { const o = ((d.images || []).find(i => i.alias === w.image) || {}).install; return o === true ? ['openssh', 'wireguard', 'htop'] : o || []; };
  const apps = () => offered().filter(a => APPS[a] && w['app_' + a]);
  const canRootLogin = () => offered().includes('nano');  // both came with MyVirt 2.3
  const rootLogin = () => w.root_login && canRootLogin() && apps().includes('openssh');
  const servers = [{ id: '', name: S.hostname }, ...S.nodes.filter(n => n.manage)];
  const STEPS = {
    vm: [['general', 'General'], ['os', 'OS'], ['system', 'System'], ['disk', 'Disk'], ['cpu', 'CPU & memory'], ['network', 'Network'], ['confirm', 'Confirm']],
    ct: [['general', 'General'], ['image', 'Image'], ['resources', 'Resources'], ['network', 'Network'], ['confirm', 'Confirm']],
  };
  let d = null, step = 0;
  const steps = () => STEPS[w.type];
  const at = () => steps()[step][0];

  async function load() {
    const [isos, pools, nets, cts] = await Promise.all([GET('/api/isos', w.node), GET('/api/storage/pools', w.node), networkOptions(w.node), GET('/api/containers', w.node)]);
    d = { isos, pools: pools.filter(p => p.active && p.name !== 'myvirt-isos'), nets: [...nets, { value: 'none', label: 'No network' }], cts, volumes: null, disks: null, images: null };
    if (!isos.some(i => i.name === w.iso)) w.iso = isos[0] ? isos[0].name : '';
    if (!d.nets.some(n => n.value === w.network)) w.network = d.nets[0].value;
    if (!d.pools.some(p => p.name === w.disk_pool)) w.disk_pool = (d.pools[0] || {}).name || '';
    if (!cts.available) w.type = 'vm';
    w.existing_disk = w.physical_disk = w.image = '';
  }
  try { await load(); } catch (e) { toast(e.message, 'error'); return; }

  const applyOsDefaults = () => {
    if (w.os_type === 'windows11') Object.assign(w, { firmware: 'uefi-secure', disk_bus: 'sata', nic_model: 'e1000e', memory_mb: Math.max(w.memory_mb, 4096), disk_gb: Math.max(w.disk_gb, 64), vcpus: Math.max(w.vcpus, 2) });
    else if (w.os_type === 'windows') Object.assign(w, { firmware: 'uefi', disk_bus: 'sata', nic_model: 'e1000e', memory_mb: Math.max(w.memory_mb, 4096), disk_gb: Math.max(w.disk_gb, 64) });
    else if (w.os_type === 'linux') Object.assign(w, { firmware: 'bios', disk_bus: 'virtio', nic_model: 'virtio' });
    else Object.assign(w, { firmware: 'bios', disk_bus: 'sata', nic_model: 'e1000e' });
  };
  const isoOpts = () => [{ value: '', label: '(none)' }, ...d.isos.map(i => ({ value: i.name, label: `${i.name} (${fmtBytes(i.size)})` }))];
  const f = o => fieldHtml({ ...o, value: w[o.name] });
  const imageVersion = i => { const v = i.alias.split('/')[1] || ''; return !v || v === i.release ? i.release || i.alias : `${v}${i.release ? ` (${i.release})` : ''}`; };
  const imageLabel = i => `${imageVersion(i)}${i.variant && i.variant !== 'default' ? ' – ' + i.variant : ''}${i.size ? ` (${fmtBytes(i.size, 0)} download)` : ''}`;

  const m = shell('Create', { wide: true });
  m.steps.hidden = false;

  const VIEW = {
    general: () => html`<div class="form-grid">
      <div class="choice full">
        ${[['vm', 'vm', 'Virtual machine', 'A complete computer of its own: any operating system, including Windows. Strictest separation.'],
          ['ct', 'box', 'Container (LXC)', d.cts.available ? 'Linux only, shares the kernel of the server. Starts in seconds and needs very little memory.' : d.cts.reason]].map(([v, ico, title, text]) => html`
        <label class="opt ${w.type === v ? 'on' : ''}"><input type="radio" name="type" value="${v}" ${raw(w.type === v ? 'checked' : '')} ${raw(v === 'ct' && !d.cts.available ? 'disabled' : '')}>
          <span>${icon(ico)} <b>${title}</b><small>${text}</small></span></label>`)}
      </div>
      ${servers.length > 1 ? f({ name: 'node', label: 'Server', type: 'select', options: servers.map(s => ({ value: s.id, label: s.name + (s.online === false ? ' (offline)' : ''), disabled: s.online === false })), full: true }) : ''}
      ${f({ name: 'name', label: 'Name', placeholder: 'e.g. web-01', hint: w.type === 'ct' ? 'Letters, digits and - (also the host name)' : 'Letters, digits, . _ -' })}
      ${w.type === 'vm' ? f({ name: 'os_type', label: 'Guest OS type', type: 'select', options: Object.entries(OS_LABEL).map(([value, label]) => ({ value, label })), hint: 'Sets sensible defaults for the next steps' }) : ''}
      ${f({ name: 'description', label: 'Notes (optional)', type: 'textarea', full: true })}</div>`,

    // ---------------- virtual machine
    os: () => html`<div class="form-grid">
      ${f({ name: 'iso', label: 'Installation ISO', type: 'select', options: isoOpts(), full: true, hint: d.isos.length ? 'Upload more on the ISO images page' : 'No ISOs yet – upload one on the ISO images page first (you can also add it later)' })}
      ${w.os_type.startsWith('windows') ? f({ name: 'driver_iso', label: 'Second CD: VirtIO driver ISO (optional)', type: 'select', options: isoOpts(), full: true, hint: 'Only needed if you pick VirtIO disk/network below. virtio-win.iso can be downloaded via the ISO page.' }) : ''}</div>`,
    system: () => html`<div class="form-grid">
      ${f({ name: 'firmware', label: 'Firmware', type: 'select', options: Object.entries(FW_LABEL).map(([value, label]) => ({ value, label })), full: true, hint: w.os_type === 'windows11' ? 'Windows 11 always gets UEFI + Secure Boot and an emulated TPM 2.0.' : 'Use UEFI for modern OSes; BIOS for maximum compatibility.' })}
      <div class="full muted small">Machine type: q35 (PCIe) · CPU: host passthrough · QEMU guest agent channel, VirtIO RNG and memory balloon are added automatically.</div></div>`,
    disk: () => {
      const usable = (d.disks || []).filter(x => !x.blocked.length);
      return html`<div class="form-grid">
        ${f({ name: 'disk_mode', label: 'Disk', type: 'select', options: [{ value: 'new', label: 'Create a new disk' }, { value: 'existing', label: 'Use an existing volume (e.g. a cloud image)' }, { value: 'physical', label: 'Hand over a whole physical disk (NVMe, SATA, USB)' }, { value: 'none', label: 'No disk' }], full: true })}
        ${w.disk_mode === 'new' ? html`
          ${f({ name: 'disk_gb', label: 'Size (GiB)', type: 'number', min: 1, step: 1, hint: 'Thin-provisioned qcow2 – only used space takes room on the host' })}
          ${f({ name: 'disk_pool', label: 'Storage pool', type: 'select', options: d.pools.map(p => ({ value: p.name, label: `${p.name} (${fmtBytes(p.available)} free)` })) })}` : ''}
        ${w.disk_mode === 'existing' ? f({ name: 'existing_disk', label: 'Volume', type: 'select', full: true, options: d.volumes && d.volumes.length ? d.volumes : [{ value: '', label: d.volumes ? 'No unused volumes found' : 'Loading…' }] }) : ''}
        ${w.disk_mode === 'physical' ? f({ name: 'physical_disk', label: 'Physical disk', type: 'select', full: true, options: usable.length ? usable.map(x => ({ value: x.id, label: physicalDiskLabel(x) })) : [{ value: '', label: d.disks ? 'No disk is free – the server uses all of them (see Host devices)' : 'Loading…' }], hint: 'The VM works directly on this disk and can read and overwrite everything on it. Snapshots and backups do not include it.' }) : ''}
        ${w.disk_mode !== 'none' ? f({ name: 'disk_bus', label: 'Bus', type: 'select', options: BUS_OPTIONS, hint: w.os_type.startsWith('windows') ? 'Windows needs the VirtIO driver ISO during setup to see VirtIO disks.' : '' }) : ''}</div>`;
    },
    cpu: () => html`<div class="form-grid">
      ${f({ name: 'vcpus', label: 'Virtual CPUs', type: 'number', min: 1, max: 512 })}
      ${f({ name: 'memory_mb', label: 'Memory (MiB)', type: 'number', min: 256, step: 256, hint: '1024 MiB = 1 GiB' })}</div>`,

    // ---------------- container
    image: () => {
      if (!d.images) return html`<div class="muted">Loading the list of images…</div>`;
      const systems = [...new Set(d.images.map(i => i.os))];
      if (!systems.includes(w.ct_os)) w.ct_os = systems[0];
      const list = d.images.filter(i => i.os === w.ct_os);
      if (!list.some(i => i.alias === w.image)) w.image = (list.find(i => /^ubuntu\/\d*[02468]\.04$|^debian\/13$/.test(i.alias)) || list[0] || {}).alias || '';  // LTS / stable, otherwise the newest
      if (w.nesting_for !== w.ct_os) { w.nesting_for = w.ct_os; w.nesting = (list[0] || {}).nesting !== false; }  // suggestion for this system, can be changed in the next step
      return html`<div class="form-grid">
        ${d.imageWarning ? html`<div class="notice warn small full">${d.imageWarning}</div>` : ''}
        ${f({ name: 'ct_os', label: 'System', type: 'select', options: systems.map(o => ({ value: o, label: o })) })}
        ${f({ name: 'image', label: 'Version', type: 'select', options: list.map(i => ({ value: i.alias, label: imageLabel(i) })) })}
        <div class="full muted small">Official images of the LXC project (images.linuxcontainers.org). The first download is kept for later containers.</div>
        <div class="stack" style="gap:10px">${f({ name: 'password', label: 'Root password (optional)', type: 'password', hint: 'The terminal in MyVirt works without it' })}
          ${canRootLogin() ? f({ name: 'root_login', label: 'Allow root login with password', type: 'checkbox', hint: 'By SSH, needs OpenSSH server. Every device in its network can then try passwords, so choose a strong one.' }) : ''}</div>
        ${f({ name: 'ssh_key', label: 'SSH public key (optional)', type: 'textarea', mono: true, placeholder: 'ssh-ed25519 AAAA…', hint: offered().length ? 'To log in as root with SSH – also tick OpenSSH server below' : 'Most images need an SSH server installed first' })}
        ${offered().length ? html`<div class="field full"><span>Install right away (optional)</span><div class="check-list inline">${offered().filter(k => APPS[k]).map(k => f({ name: 'app_' + k, label: APPS[k], type: 'checkbox' }))}</div>
          <small class="hint">Needs internet access; creating the container then takes longer. SSH accepts the key above, and the root password only if you allow it.</small></div>` : ''}</div>`;
    },
    resources: () => html`<div class="form-grid">
      ${f({ name: 'ct_vcpus', label: 'CPUs', type: 'number', min: 1, max: 512, hint: 'Can be changed while it runs' })}
      ${f({ name: 'ct_memory', label: 'Memory limit (MiB)', type: 'number', min: 64, step: 64, hint: 'Upper limit; only what is used is taken' })}
      ${f({ name: 'ct_disk', label: 'Disk limit (GiB)', type: 'number', min: 1, step: 1, hint: 'Can be changed later' })}
      ${f({ name: 'nesting', label: 'Allow nesting – most systems need it for their network, also for Docker or Podman', type: 'checkbox', full: true })}</div>`,

    // ---------------- both
    network: () => html`<div class="form-grid">
      ${f({ name: 'network', label: 'Network', type: 'select', options: d.nets, full: true, hint: 'NAT: reaches the internet, but is hidden behind the server (ports can be forwarded). Host bridge: full member of your LAN.' })}
      ${w.type === 'vm' && w.network !== 'none' ? f({ name: 'nic_model', label: 'Model', type: 'select', full: true, options: NIC_MODELS }) : ''}</div>`,
    confirm: () => {
      const net = html`<dt>Network</dt><dd>${(d.nets.find(n => n.value === w.network) || {}).label}${w.type === 'vm' && w.network !== 'none' ? ` (${w.nic_model})` : ''}</dd>`;
      const pd = (d.disks || []).find(x => x.id === w.physical_disk);
      return html`<dl class="kv"><dt>Name</dt><dd><b>${w.name}</b>${servers.length > 1 ? html` <span class="muted">on ${servers.find(s => s.id === w.node).name}</span>` : ''}</dd>
        ${w.type === 'vm' ? html`
          <dt>OS type</dt><dd>${OS_LABEL[w.os_type]}</dd>
          <dt>ISO</dt><dd>${w.iso || '–'}${w.driver_iso ? ' + ' + w.driver_iso : ''}</dd>
          <dt>Firmware</dt><dd>${FW_LABEL[w.os_type === 'windows11' ? 'uefi-secure' : w.firmware]}${w.os_type === 'windows11' ? ' · TPM 2.0' : ''}</dd>
          <dt>Disk</dt><dd>${{ new: `${w.disk_gb} GiB on ${w.disk_pool} (${w.disk_bus})`, existing: `${w.existing_disk} (${w.disk_bus})`, physical: pd ? `${physicalDiskLabel(pd)} (${w.disk_bus})` : '', none: 'none' }[w.disk_mode]}</dd>
          <dt>CPU / RAM</dt><dd>${w.vcpus} vCPUs · ${fmtMiB(w.memory_mb)}</dd>` : html`
          <dt>Image</dt><dd>${w.image}</dd>
          <dt>Limits</dt><dd>${w.ct_vcpus} CPU${w.ct_vcpus > 1 ? 's' : ''} · ${fmtMiB(w.ct_memory)} memory · ${w.ct_disk} GiB disk</dd>
          ${apps().length ? html`<dt>Programs</dt><dd>${apps().map(a => APPS[a]).join(', ')}</dd>` : ''}
          ${rootLogin() ? html`<dt>SSH</dt><dd>root may log in with the password</dd>` : ''}
          ${w.nesting ? html`<dt>Nesting</dt><dd>allowed</dd>` : ''}`}
        ${net}</dl>
        ${w.type === 'vm' && w.disk_mode === 'physical' && pd && pd.content.length ? html`<div class="notice warn small">This disk is not empty (${diskContent(pd)}). Installing a system on it erases that data.</div>` : ''}
        <div class="stack" style="gap:8px">
          ${f({ name: 'start', label: 'Start it after creation', type: 'checkbox' })}
          ${f({ name: 'autostart', label: 'Start at boot (start automatically when the server boots)', type: 'checkbox' })}</div>`;
    },
  };

  function render() {
    setHTML(m.steps, html`${steps().map(([, s], i) => html`<span class="${i === step ? 'on' : i < step ? 'done' : ''}">${i + 1}. ${s}</span>`)}`);
    setHTML(m.content, VIEW[at()]());
    setHTML(m.foot, html`<button type="button" data-w="cancel">Cancel</button><span class="grow"></span>
      ${step > 0 ? html`<button type="button" data-w="back">Back</button>` : ''}
      ${step < steps().length - 1 ? html`<button type="submit" class="primary">Next</button>` : html`<button type="submit" class="primary">${icon('plus')} Create</button>`}`);
    if (step === 0 && !w.name) $('[name=name]', m.content).focus();
    if (at() === 'disk') loadDisks();
    if (at() === 'image' && !d.images) loadImages();
  }
  async function loadDisks() {
    const cur = d;
    if (w.disk_mode === 'existing' && !cur.volumes) {
      cur.volumes = [];
      for (const p of cur.pools) {
        try {
          const vols = await GET(`/api/storage/pools/${encodeURIComponent(p.name)}/volumes`, w.node);
          vols.filter(v => !v.used_by.length).forEach(v => cur.volumes.push({ value: v.path, label: `${p.name}/${v.name} (${fmtBytes(v.capacity)}, ${v.format})` }));
        } catch (e) { /* the pool is missing in the list */ }
      }
      if (cur.volumes.length) w.existing_disk = cur.volumes[0].value;
      if (cur === d && at() === 'disk') render();
    }
    if (w.disk_mode === 'physical' && !cur.disks) {
      try { cur.disks = await GET('/api/host/disks', w.node); } catch (e) { m.error(e.message); return; }
      w.physical_disk = (cur.disks.find(x => !x.blocked.length) || {}).id || '';
      if (cur === d && at() === 'disk') render();
    }
  }
  async function loadImages() {
    const cur = d;
    try {
      const r = await GET('/api/containers/images', w.node);
      cur.images = r.images; cur.imageWarning = r.warning;
      if (cur === d && at() === 'image') render();
    } catch (e) { m.error(e.message); }
  }
  function collect() {
    $$('[name]', m.content).forEach(el => {
      if (!(el.name in w) || (el.type === 'radio' && !el.checked)) return;
      w[el.name] = el.type === 'checkbox' ? el.checked : el.type === 'number' ? Number(el.value) : el.value;
    });
  }
  m.content.addEventListener('change', async e => {
    const n = e.target.name;
    if (!['type', 'node', 'os_type', 'disk_mode', 'network', 'ct_os', 'root_login', 'app_openssh'].includes(n)) return;
    collect();
    if (n === 'root_login' && w.root_login) w.app_openssh = true;
    if (n === 'app_openssh' && !w.app_openssh) w.root_login = false;
    if (n === 'os_type') applyOsDefaults();
    if (n === 'node') {
      m.error('');
      try { await load(); } catch (ex) { m.error(ex.message); w.node = node; await load().catch(() => {}); }
    }
    render();
  });
  function validate() {
    const ct = w.type === 'ct';
    const check = {
      general: () => {
        if (ct ? !/^[A-Za-z]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$/.test(w.name) : !/^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$/.test(w.name)) throw new Error(ct ? 'Please enter a name: letters, digits and -, starting with a letter' : 'Please enter a valid name (letters, digits, . _ -)');
        if ((S.machines[w.node] || []).some(v => v.name === w.name && v.type === w.type)) throw new Error('A machine with this name already exists');
      },
      disk: () => {
        if (w.disk_mode === 'new' && !(w.disk_gb > 0)) throw new Error('Disk size must be greater than 0');
        if (w.disk_mode === 'existing' && !w.existing_disk) throw new Error('Select a volume');
        if (w.disk_mode === 'physical' && !w.physical_disk) throw new Error('No physical disk is free');
      },
      cpu: () => { if (!(w.vcpus >= 1) || !(w.memory_mb >= 128)) throw new Error('Check CPU and memory values'); },
      image: () => {
        if (!w.image) throw new Error('Choose an image');
        if (rootLogin() && !w.password) throw new Error('Enter a root password, or untick "Allow root login with password"');
      },
      resources: () => { if (!(w.ct_vcpus >= 1) || !(w.ct_memory >= 64) || !(w.ct_disk >= 1)) throw new Error('Check the values'); },
      network: () => { if (ct && w.network === 'none' && apps().length) throw new Error('Without a network the chosen programs cannot be installed'); },
    }[at()];
    if (check) check();
  }
  m.foot.addEventListener('click', e => {
    const b = e.target.closest('[data-w]');
    if (!b) return;
    if (b.dataset.w === 'cancel') m.close(null);
    if (b.dataset.w === 'back') { collect(); m.error(''); step--; render(); }
  });

  async function createVM() {
    const r = await POST('/api/vms', {
      name: w.name, description: w.description, os_type: w.os_type, firmware: w.firmware, vcpus: w.vcpus, memory_mb: w.memory_mb,
      disk_gb: w.disk_mode === 'new' ? w.disk_gb : 0, disk_pool: w.disk_pool, disk_bus: w.disk_bus,
      existing_disk: w.disk_mode === 'existing' ? w.existing_disk : null,
      physical_disk: w.disk_mode === 'physical' ? w.physical_disk : null,
      iso: w.iso || null, driver_iso: w.os_type.startsWith('windows') && w.driver_iso ? w.driver_iso : null,
      network: w.network, nic_model: w.nic_model, autostart: w.autostart, start: w.start,
    }, w.node);
    m.close(r);
    toast(`VM ${r.name} created${r.started ? ' and started' : ''}`, 'ok');
    showNote(r);
    if (r.warning) toast(r.warning, 'error', 10000);
    await refreshVMs(true);
    go(`#/vm/${r.uuid}/${r.started ? 'console' : 'summary'}`, w.node);
  }
  async function createCT() {
    const r = await POST('/api/containers', {
      name: w.name, description: w.description, image: w.image, vcpus: w.ct_vcpus, memory_mb: w.ct_memory, disk_gb: w.ct_disk,
      network: w.network, password: w.password, ssh_key: w.ssh_key, nesting: w.nesting, install: apps(), root_login: rootLogin(), autostart: w.autostart, start: w.start,
    }, w.node);
    m.close(r);
    toast(`Creating container ${w.name} – progress is shown under Tasks`, 'ok');
    const before = location.hash;
    watchTask(r.task, async t => {
      await refreshVMs(true);
      const c = (S.machines[w.node] || []).find(v => v.type === 'ct' && v.name === w.name);
      if (t.status === 'ok' && c && location.hash === before) location.hash = guestLink(c) + (w.start ? '/terminal' : '');
    }, w.node);
  }
  m.form.onsubmit = async e => {
    e.preventDefault();
    collect();
    try { validate(); } catch (ex) { m.error(ex.message); return; }
    m.error('');
    if (step < steps().length - 1) { step++; render(); return; }
    const btn = $('button[type=submit]', m.foot);
    btn.disabled = true;
    try { await (w.type === 'ct' ? createCT() : createVM()); } catch (ex) { m.error(ex.message); btn.disabled = false; }
  };
  render();
}
