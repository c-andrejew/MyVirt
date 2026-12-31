'use strict';
/* MyVirt web UI – dependency-free single page app. */

// =====================================================================
// utilities
// =====================================================================
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
const ESC = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ESC[c]);
class Raw { constructor(s) { this.s = s; } toString() { return this.s; } }
const raw = s => new Raw(String(s));
function part(v) {
  if (v instanceof Raw) return v.s;
  if (Array.isArray(v)) return v.map(part).join('');
  if (v === false || v === null || v === undefined) return '';
  return esc(v);
}
function html(strings, ...vals) {
  let out = strings[0];
  vals.forEach((v, i) => { out += part(v) + strings[i + 1]; });
  return raw(out);
}
const setHTML = (el, h) => { el.innerHTML = String(h); };

function fmtBytes(b, d = 1) {
  if (b === null || b === undefined || isNaN(b)) return '–';
  const u = ['B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB'];
  let i = 0; b = Number(b);
  while (Math.abs(b) >= 1024 && i < u.length - 1) { b /= 1024; i++; }
  return (i ? b.toFixed(d) : b.toFixed(0)) + ' ' + u[i];
}
const fmtRate = b => (b === null || b === undefined ? '–' : fmtBytes(b) + '/s');
const fmtPct = (v, d = 1) => (v === null || v === undefined || isNaN(v) ? '–' : Number(v).toFixed(d) + ' %');
const fmtMiB = mb => fmtBytes(mb * 1048576, mb > 1024 && mb % 1024 ? 1 : 0);
function fmtDur(s) {
  if (s === null || s === undefined) return '–';
  s = Math.max(0, Math.floor(s));
  const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
  if (d) return `${d}d ${h}h ${m}m`;
  if (h) return `${h}h ${m}m`;
  if (m) return `${m}m ${s % 60}s`;
  return `${s}s`;
}
const fmtTime = ts => (ts ? new Date(ts * 1000).toLocaleString() : '–');
function fmtAgo(ts) {
  const s = Date.now() / 1000 - ts;
  if (s < 60) return 'just now';
  if (s < 3600) return Math.floor(s / 60) + ' min ago';
  if (s < 86400) return Math.floor(s / 3600) + ' h ago';
  return new Date(ts * 1000).toLocaleDateString();
}
const STATE_LABEL = { running: 'Running', stopped: 'Stopped', paused: 'Paused', crashed: 'Crashed', 'shutting-down': 'Shutting down', suspended: 'Suspended', unknown: 'Unknown' };
const OS_LABEL = { linux: 'Linux', windows: 'Windows (10 / Server)', windows11: 'Windows 11', other: 'Other' };
const FW_LABEL = { bios: 'BIOS (SeaBIOS)', uefi: 'UEFI (OVMF)', 'uefi-secure': 'UEFI + Secure Boot' };
const badge = st => html`<span class="badge ${st}"><span class="dot ${st}"></span>${STATE_LABEL[st] || st}</span>`;
function usageBar(used, total, fmt = fmtBytes) {
  const pct = total ? Math.min(100, used / total * 100) : 0;
  const cls = pct > 90 ? 'bad' : pct > 75 ? 'warn' : '';
  return html`<div class="usage"><div class="bar ${cls}"><span style="width:${pct.toFixed(1)}%"></span></div>
    <div class="nums"><span>${fmt(used)} / ${fmt(total)}</span><span>${pct.toFixed(0)} %</span></div></div>`;
}

// =====================================================================
// icons (simple stroke icons drawn for this project)
// =====================================================================
const ICONS = {
  dashboard: '<rect x="3" y="3" width="7" height="9" rx="1"/><rect x="14" y="3" width="7" height="5" rx="1"/><rect x="14" y="12" width="7" height="9" rx="1"/><rect x="3" y="16" width="7" height="5" rx="1"/>',
  uptime: '<polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/>',
  vm: '<rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/>',
  storage: '<ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M21 12c0 1.66-4 3-9 3s-9-1.34-9-3"/><path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5"/>',
  disc: '<circle cx="12" cy="12" r="10"/><circle cx="12" cy="12" r="3"/>',
  network: '<rect x="9" y="2" width="6" height="6" rx="1"/><rect x="2" y="16" width="6" height="6" rx="1"/><rect x="16" y="16" width="6" height="6" rx="1"/><path d="M5 16v-4h14v4M12 8v4"/>',
  usb: '<path d="M12 3v13"/><circle cx="12" cy="19" r="2.5"/><path d="M12 13l-5-3V7M12 11l5-3V6"/><rect x="5.5" y="5" width="3" height="2"/><circle cx="17" cy="5" r="1.3"/>',
  tasks: '<line x1="9" y1="6" x2="21" y2="6"/><line x1="9" y1="12" x2="21" y2="12"/><line x1="9" y1="18" x2="21" y2="18"/><circle cx="4.5" cy="6" r="1.2"/><circle cx="4.5" cy="12" r="1.2"/><circle cx="4.5" cy="18" r="1.2"/>',
  settings: '<line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/><line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/><line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/><line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/><line x1="17" y1="16" x2="23" y2="16"/>',
  plus: '<line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/>',
  x: '<line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/>',
  play: '<polygon points="6 4 20 12 6 20 6 4"/>',
  stop: '<rect x="5" y="5" width="14" height="14" rx="1"/>',
  pause: '<rect x="6" y="4" width="4" height="16"/><rect x="14" y="4" width="4" height="16"/>',
  power: '<path d="M18.4 6.6a9 9 0 1 1-12.8 0"/><line x1="12" y1="2" x2="12" y2="12"/>',
  refresh: '<path d="M21 12a9 9 0 1 1-3-6.7L21 8"/><path d="M21 3v5h-5"/>',
  terminal: '<rect x="2" y="3" width="20" height="18" rx="2"/><polyline points="6 9 10 12 6 15"/><line x1="12" y1="15" x2="17" y2="15"/>',
  trash: '<polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6M14 11v6M9 6V4h6v2"/>',
  copy: '<rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>',
  logout: '<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><polyline points="16 17 21 12 16 7"/><line x1="21" y1="12" x2="9" y2="12"/>',
  menu: '<line x1="3" y1="6" x2="21" y2="6"/><line x1="3" y1="12" x2="21" y2="12"/><line x1="3" y1="18" x2="21" y2="18"/>',
  moon: '<path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/>',
  sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/>',
  more: '<circle cx="5" cy="12" r="1.3"/><circle cx="12" cy="12" r="1.3"/><circle cx="19" cy="12" r="1.3"/>',
  external: '<path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/>',
  upload: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/>',
  download: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/>',
  archive: '<rect x="2" y="3" width="20" height="5" rx="1"/><path d="M4 8v12a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1V8"/><line x1="10" y1="13" x2="14" y2="13"/>',
  server: '<rect x="2" y="3" width="20" height="7" rx="2"/><rect x="2" y="14" width="20" height="7" rx="2"/><line x1="6" y1="6.5" x2="6.01" y2="6.5"/><line x1="6" y1="17.5" x2="6.01" y2="17.5"/>',
  box: '<path d="M21 8l-9-5-9 5v8l9 5 9-5V8z"/><path d="M3 8l9 5 9-5M12 13v8"/>',
  camera: '<path d="M23 19a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4l2-3h6l2 3h4a2 2 0 0 1 2 2z"/><circle cx="12" cy="13" r="4"/>',
  move: '<path d="M5 12h14"/><polyline points="13 6 19 12 13 18"/>',
  link: '<path d="M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7"/><path d="M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7"/>',
  lock: '<rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/>',
  up: '<polyline points="18 15 12 9 6 15"/>',
  down: '<polyline points="6 9 12 15 18 9"/>',
};
const icon = (name, cls = 'ico') => raw(`<svg class="${cls}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${ICONS[name] || ''}</svg>`);
const LOGO = raw('<svg viewBox="0 0 32 32"><rect x="3" y="5" width="26" height="9" rx="2" fill="#2563eb"/><rect x="3" y="18" width="26" height="9" rx="2" fill="#16a34a"/><circle cx="8" cy="9.5" r="1.6" fill="#fff"/><circle cx="8" cy="22.5" r="1.6" fill="#fff"/></svg>');

// =====================================================================
// API
// =====================================================================
// Every page and every request belongs to one server: '' is the one this page was loaded
// from, otherwise the id of a linked server (#/@id/…), reached through this one.
const viaNode = (path, node) => (node && path.startsWith('/api/') && !/^\/api\/(auth|nodes)\b/.test(path)
  ? `/api/nodes/${node}/p/${path.slice(5)}` : path);

async function api(method, path, body, node = S.node) {
  const opts = { method, headers: { 'X-MyVirt': '1' }, credentials: 'same-origin' };
  if (body !== undefined) { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(body); }
  let res;
  try { res = await fetch(viaNode(path, node), opts); } catch (e) { throw new Error('Server not reachable'); }
  if (res.status === 401 && !path.startsWith('/api/auth/')) { showLogin(); throw new Error('Session expired – please log in again'); }
  const ct = res.headers.get('content-type') || '';
  const data = ct.includes('json') ? await res.json() : await res.text();
  if (!res.ok) {
    let msg = data && data.detail !== undefined ? data.detail : (typeof data === 'string' && data ? data : res.statusText);
    if (Array.isArray(msg)) msg = msg.map(e => (e.loc ? e.loc.filter(x => x !== 'body').join('.') + ': ' : '') + e.msg).join('; ');
    throw new Error(msg);
  }
  return data;
}
const GET = (p, node) => api('GET', p, undefined, node);
const POST = (p, b, node) => api('POST', p, b ?? {}, node);
const PUT = (p, b, node) => api('PUT', p, b ?? {}, node);
const DEL = (p, node) => api('DELETE', p, undefined, node);

function toast(msg, kind = 'info', ms = 5000) {
  const t = document.createElement('div');
  t.className = 'toast ' + kind;
  t.textContent = msg;
  const box = $('#toasts');
  box.appendChild(t);
  while (box.children.length > 4) box.firstElementChild.remove();
  setTimeout(() => t.remove(), ms);
}
async function run(promiseFn, okMsg) {
  try {
    const r = await promiseFn();
    if (okMsg) toast(okMsg, 'ok');
    if (r && r.pending_restart) toast('Saved. The change takes effect after the VM is stopped and started again.', 'info', 7000);
    if (r && r.note) toast(r.note, 'info', 7000);
    return r;
  } catch (e) { toast(e.message, 'error', 8000); return null; }
}

// =====================================================================
// modal dialogs
// =====================================================================
const openDialogs = new Set();
function shell(title, { wide = false } = {}) {
  const bg = document.createElement('div');
  bg.className = 'modal-bg';
  setHTML(bg, html`<form class="modal ${wide ? 'wide' : ''}" novalidate>
    <div class="modal-head"><h2>${title}</h2><button type="button" class="icon" data-close title="Close">${icon('x')}</button></div>
    <div class="steps" hidden></div>
    <div class="modal-body"><div class="content stack"></div><div class="err" hidden></div></div>
    <div class="modal-foot"></div></form>`);
  document.body.appendChild(bg);
  const form = bg.firstElementChild;
  let resolveFn;
  const promise = new Promise(r => { resolveFn = r; });
  const onKey = e => { if (e.key === 'Escape') close(null); };
  function close(v) { bg.remove(); openDialogs.delete(close); document.removeEventListener('keydown', onKey); resolveFn(v); }
  openDialogs.add(close);
  document.addEventListener('keydown', onKey);
  $('[data-close]', form).onclick = () => close(null);
  const err = $('.err', form);
  return {
    form, close, promise,
    content: $('.content', form), foot: $('.modal-foot', form), steps: $('.steps', form),
    error(msg) { err.textContent = msg || ''; err.hidden = !msg; },
  };
}

function modal({ title, body, wide, buttons = [{ label: 'Close' }], onMount }) {
  const m = shell(title, { wide });
  setHTML(m.content, body);
  const exec = async (b, el) => {
    if (!b.action) return m.close(b.value ?? null);
    m.error(''); el.disabled = true;
    try { const v = await b.action(m.form); if (v !== false) m.close(v === undefined ? true : v); }
    catch (e) { m.error(e.message); }
    finally { el.disabled = false; }
  };
  buttons.forEach(b => {
    const el = document.createElement('button');
    el.className = b.cls || '';
    el.textContent = b.label;
    if (b.submit) { el.type = 'submit'; m.form.onsubmit = e => { e.preventDefault(); exec(b, el); }; }
    else { el.type = 'button'; el.onclick = () => exec(b, el); }
    m.foot.appendChild(el);
  });
  if (!buttons.some(b => b.submit)) m.form.onsubmit = e => e.preventDefault();
  if (onMount) onMount(m.form, m);
  const first = $('input:not([type=checkbox]):not([type=hidden]), select, textarea', m.form);
  if (first) setTimeout(() => first.focus(), 30);
  return m.promise;
}

function confirmDialog(title, message, { okLabel = 'OK', danger = false } = {}) {
  return modal({
    title, body: html`<div>${message}</div>`,
    buttons: [{ label: 'Cancel' }, { label: okLabel, cls: danger ? 'danger solid' : 'primary', submit: true, action: () => true }],
  });
}

// Field types: text, number, password, textarea, select, checkbox, multi (list of checkboxes)
// and info (text between the fields). show(values) decides whether a field is visible.
function fieldHtml(f) {
  const full = f.full ? 'full' : '';
  const hint = f.hint ? html`<small class="hint">${f.hint}</small>` : '';
  if (f.type === 'info') return html`<div class="full ${f.cls || 'muted small'}" data-f="${f.name || ''}">${f.html}</div>`;
  if (f.type === 'checkbox') {
    return html`<label class="check ${full}" data-f="${f.name}"><input type="checkbox" name="${f.name}" ${raw(f.value ? 'checked' : '')}> <span>${f.label}${f.hint ? html`<br>${hint}` : ''}</span></label>`;
  }
  if (f.type === 'multi') {
    const on = new Set((f.value || []).map(String));
    return html`<div class="field full" data-f="${f.name}"><span>${f.label}</span><div class="check-list ${f.inline ? 'inline' : ''}">${f.options.length ? f.options.map(o =>
      html`<label class="check"><input type="checkbox" data-multi="${f.name}" value="${o.value}" ${raw(on.has(String(o.value)) ? 'checked' : '')}> <span>${o.label}</span></label>`)
      : html`<span class="muted small">${f.empty || 'Nothing to choose from'}</span>`}</div>${hint}</div>`;
  }
  let input;
  if (f.type === 'select') {
    input = html`<select name="${f.name}">${f.options.map(o => html`<option value="${o.value}" ${raw(String(o.value) === String(f.value ?? '') ? 'selected' : '')} ${raw(o.disabled ? 'disabled' : '')}>${o.label}</option>`)}</select>`;
  } else if (f.type === 'textarea') {
    input = html`<textarea name="${f.name}" class="${f.mono ? 'mono' : ''}" rows="${f.rows || 3}" placeholder="${f.placeholder || ''}" spellcheck="false">${f.value ?? ''}</textarea>`;
  } else {
    const extra = ['min', 'max', 'step', 'placeholder'].filter(k => f[k] !== undefined).map(k => `${k}="${esc(f[k])}"`).join(' ');
    input = html`<input name="${f.name}" type="${f.type || 'text'}" value="${f.value ?? ''}" ${raw(extra)} autocomplete="${f.type === 'password' ? 'new-password' : 'off'}" spellcheck="false">`;
  }
  return html`<label class="field ${full}" data-f="${f.name}"><span>${f.label}</span>${input}${hint}</label>`;
}
function readFields(root, fields) {
  const out = {};
  for (const f of fields) {
    if (f.type === 'info') continue;
    if (f.type === 'multi') { out[f.name] = $$(`[data-multi="${f.name}"]`, root).filter(c => c.checked).map(c => c.value); continue; }
    const el = root.querySelector(`[name="${f.name}"]`);
    if (!el) continue;
    if (f.type === 'checkbox') out[f.name] = el.checked;
    else if (f.type === 'number') out[f.name] = el.value === '' ? null : Number(el.value);
    else out[f.name] = el.value;
  }
  return out;
}
function formModal({ title, fields, okLabel = 'Save', danger = false, wide = false, intro = null, onSubmit, onMount }) {
  const body = html`${intro ? html`<div class="muted">${intro}</div>` : ''}<div class="form-grid">${fields.map(fieldHtml)}</div>`;
  return modal({
    title, body, wide,
    onMount: (form, m) => {
      const update = () => {
        const v = readFields(form, fields);
        fields.forEach(f => { if (f.show) $(`[data-f="${f.name}"]`, form).hidden = !f.show(v); });
      };
      form.addEventListener('change', update);
      update();
      if (onMount) onMount(form, m);
    },
    buttons: [{ label: 'Cancel' }, { label: okLabel, cls: danger ? 'danger solid' : 'primary', submit: true, action: root => onSubmit(readFields(root, fields)) }],
  });
}

// =====================================================================
// charts (inline SVG line charts with hover)
// =====================================================================
function lineChart(el, opts) {
  el._chart = opts;
  const { series, yFmt = v => v.toFixed(0), yMax = null } = opts;
  const W = el.clientWidth || 600, H = el.clientHeight || 170;
  const pad = { l: 64, r: 8, t: 8, b: 22 };
  const pts = series.flatMap(s => s.points.filter(p => p[1] !== null && p[1] !== undefined));
  if (!pts.length) { setHTML(el, html`<div class="empty small">No data for this period yet</div>`); return; }
  let tMin = Math.min(...pts.map(p => p[0])), tMax = Math.max(...pts.map(p => p[0]));
  if (opts.tMin) tMin = Math.min(tMin, opts.tMin);
  if (tMax === tMin) tMax = tMin + 1;
  let vMax = yMax || Math.max(...pts.map(p => p[1])) * 1.15;
  if (!vMax || vMax <= 0) vMax = 1;
  const X = t => pad.l + (t - tMin) / (tMax - tMin) * (W - pad.l - pad.r);
  const Y = v => pad.t + (1 - v / vMax) * (H - pad.t - pad.b);
  const ts = [...new Set(pts.map(p => p[0]))].sort((a, b) => a - b);
  let step = Infinity;
  for (let i = 1; i < ts.length; i++) step = Math.min(step, ts[i] - ts[i - 1]);
  if (!isFinite(step)) step = 60;
  const span = tMax - tMin;
  const tfmt = t => {
    const d = new Date(t * 1000);
    return span > 2 * 86400 ? d.toLocaleDateString([], { day: '2-digit', month: '2-digit' }) + ' ' + d.toLocaleTimeString([], { hour: '2-digit' })
      : d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  };
  let svg = '';
  for (let i = 0; i <= 4; i++) {
    const v = vMax * i / 4, y = Y(v);
    svg += `<line class="grid-line" x1="${pad.l}" x2="${W - pad.r}" y1="${y}" y2="${y}"/>`;
    svg += `<text class="axis" x="${pad.l - 6}" y="${y + 3.5}" text-anchor="end">${esc(yFmt(v))}</text>`;
  }
  for (let i = 0; i <= 4; i++) {
    const t = tMin + (tMax - tMin) * i / 4;
    svg += `<text class="axis" x="${X(t)}" y="${H - 4}" text-anchor="${i === 0 ? 'start' : i === 4 ? 'end' : 'middle'}">${esc(tfmt(t))}</text>`;
  }
  series.forEach(s => {
    let d = '', area = '', prev = null, segStart = null;
    const flushArea = lastX => { if (segStart !== null) area += `L${lastX},${Y(0)}L${segStart},${Y(0)}Z`; };
    s.points.forEach(([t, v]) => {
      if (v === null || v === undefined) { prev = null; return; }
      const x = X(t).toFixed(1), y = Y(Math.min(v, vMax)).toFixed(1);
      if (prev === null || t - prev[0] > step * 2.5) {
        if (prev) flushArea(X(prev[0]).toFixed(1));
        d += `M${x},${y}`; area += `M${x},${y}`; segStart = x;
      } else { d += `L${x},${y}`; area += `L${x},${y}`; }
      prev = [t, v];
    });
    if (prev) flushArea(X(prev[0]).toFixed(1));
    svg += `<path d="${area}" style="fill:${s.color};opacity:.10"/>`;
    svg += `<path d="${d}" style="fill:none;stroke:${s.color};stroke-width:1.6;stroke-linejoin:round"/>`;
  });
  svg += `<line class="hover-line" x1="0" x2="0" y1="${pad.t}" y2="${H - pad.b}" style="stroke:var(--muted)" stroke-dasharray="3 3" visibility="hidden"/>`;
  svg += `<rect class="hover" x="${pad.l}" y="${pad.t}" width="${W - pad.l - pad.r}" height="${H - pad.t - pad.b}" fill="transparent"/>`;
  setHTML(el, raw(`<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">${svg}</svg><div class="tip" hidden></div>`));
  const hover = $('.hover', el), line = $('.hover-line', el), tip = $('.tip', el);
  hover.addEventListener('mousemove', e => {
    const r = el.getBoundingClientRect();
    const t = tMin + (e.clientX - r.left - pad.l) / (W - pad.l - pad.r) * (tMax - tMin);
    let best = ts[0];
    for (const x of ts) if (Math.abs(x - t) < Math.abs(best - t)) best = x;
    const x = X(best);
    line.setAttribute('x1', x); line.setAttribute('x2', x); line.setAttribute('visibility', 'visible');
    const rows = series.map(s => {
      const p = s.points.find(q => q[0] === best);
      return `<div><i style="display:inline-block;width:8px;height:8px;border-radius:2px;background:${s.color};margin-right:6px"></i>${esc(s.label)}: <b>${p && p[1] !== null ? esc(yFmt(p[1])) : '–'}</b></div>`;
    }).join('');
    tip.innerHTML = `<div class="muted">${esc(new Date(best * 1000).toLocaleString())}</div>${rows}`;
    tip.hidden = false;
    const left = x + 12 + tip.offsetWidth > W ? x - tip.offsetWidth - 12 : x + 12;
    tip.style.left = left + 'px'; tip.style.top = '6px';
  });
  hover.addEventListener('mouseleave', () => { tip.hidden = true; line.setAttribute('visibility', 'hidden'); });
}
let resizeTimer = null;
window.addEventListener('resize', () => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => $$('.chart').forEach(el => el._chart && lineChart(el, el._chart)), 150);
});
const legend = series => html`<div class="legend">${series.map(s => html`<span><i style="background:${s.color}"></i>${s.label}</span>`)}</div>`;
const rangeButtons = (current, ranges = ['1h', '24h', '7d', '30d']) =>
  html`<div class="btn-group">${ranges.map(r => html`<button type="button" class="sm ${r === current ? 'on' : ''}" data-range="${r}">${r}</button>`)}</div>`;

function chartCard(id, title) {
  return html`<div class="card"><div class="card-head"><h3>${title}</h3><span id="${id}-legend"></span></div>
    <div class="card-body"><div class="chart" id="${id}"></div></div></div>`;
}
function drawMetricCharts(prefix, rows, { host = false } = {}) {
  const col = n => `var(--c${n})`;
  const P = k => rows.map(r => [r.t, r[k]]);
  const memTotal = Math.max(0, ...rows.map(r => r.mem_total || 0));
  const defs = [
    ['cpu', [{ label: 'CPU', color: col(1), points: P('cpu') }], { yFmt: v => v.toFixed(0) + ' %', yMax: 100 }],
    ['mem', [{ label: 'Used', color: col(2), points: P('mem_used') }], { yFmt: v => fmtBytes(v, 1), yMax: memTotal || null }],
    ['net', [{ label: 'In', color: col(1), points: P('net_rx') }, { label: 'Out', color: col(3), points: P('net_tx') }], { yFmt: fmtRate }],
    ['disk', [{ label: 'Read', color: col(4), points: P('disk_rd') }, { label: 'Write', color: col(3), points: P('disk_wr') }], { yFmt: fmtRate }],
  ];
  defs.forEach(([k, series, o]) => {
    const el = document.getElementById(`${prefix}-${k}`);
    if (!el) return;
    lineChart(el, { series, ...o });
    const lg = document.getElementById(`${prefix}-${k}-legend`);
    if (lg) setHTML(lg, legend(series));
  });
  if (host) { /* reserved for host-only charts */ }
}

// =====================================================================
// app state, routing, layout
// =====================================================================
// S.vms: machines (VMs and containers) of the server being shown; S.machines: of every server
const S = { user: null, self: null, node: '', nodes: [], machines: { '': [] }, vms: [], timers: [], token: 0, hostname: location.hostname, navTimer: null };
const uploads = [];

// Periodic refresh that never overlaps: if a request is slow, the next tick is
// skipped instead of piling up more requests on the server.
function every(ms, fn) {
  let busy = false;
  S.timers.push(setInterval(async () => {
    if (busy) return;
    busy = true;
    try { await fn(); } catch (e) { /* poll errors are shown elsewhere */ } finally { busy = false; }
  }, ms));
}
const showNote = r => { if (r && r.note) toast(r.note, 'info', 10000); return r; };
function clearTimers() { S.timers.forEach(clearInterval); S.timers = []; }
const link = (hash, node = S.node) => (node && !hash.startsWith('#/@') ? hash.replace('#/', `#/@${node}/`) : hash);
const go = (hash, node) => { const h = link(hash, node); if (location.hash === h) route(); else location.hash = h; };
const guestLink = v => link(`#/${v.type === 'ct' ? 'ct' : 'vm'}/${v.uuid}`, v.node ?? S.node);
const nodeName = (node = S.node) => (node ? (S.nodes.find(n => n.id === node) || {}).name || 'linked server' : S.hostname);

async function boot() {
  try {
    const me = await api('GET', '/api/auth/me');
    S.user = me.username;
  } catch (e) { showLogin(); return; }
  try { S.self = await GET('/api/nodes/self', ''); S.hostname = S.self.name; } catch (e) { /* the address is shown instead */ }
  renderShell();
  await refreshVMs();
  if (S.navTimer) clearInterval(S.navTimer);
  S.navTimer = setInterval(refreshVMs, 5000);
  route();
}

function showLogin() {
  clearTimers();
  if (S.navTimer) { clearInterval(S.navTimer); S.navTimer = null; }
  if ($('#login-form')) return;
  setHTML($('#root'), html`<div class="login-wrap"><form class="card login" id="login-form">
    <div class="brand">${LOGO} MyVirt</div>
    <label class="field"><span>Username</span><input name="username" autocomplete="username" required value="admin"></label>
    <label class="field"><span>Password</span><input name="password" type="password" autocomplete="current-password" required></label>
    <div class="err" style="color:var(--bad)" hidden></div>
    <button class="primary" type="submit">Log in</button>
    <div class="muted small" style="text-align:center">Lost the password? Run <code>sudo myvirt-admin set-password admin</code> on the server.</div>
  </form></div>`);
  const f = $('#login-form');
  $('[name=password]', f).focus();
  f.onsubmit = async e => {
    e.preventDefault();
    const err = $('.err', f);
    err.hidden = true;
    try {
      await api('POST', '/api/auth/login', { username: f.username.value, password: f.password.value });
      boot();
    } catch (ex) { err.textContent = ex.message; err.hidden = false; }
  };
}

function renderShell() {
  setHTML($('#root'), html`<div class="app">
    <header class="topbar">
      <button class="icon menu-btn" id="menu-btn" title="Menu">${icon('menu')}</button>
      <a class="brand" href="#/" style="color:inherit;text-decoration:none">${LOGO} MyVirt</a>
      <span class="node" id="node-name">${S.hostname}</span>
      <span class="grow"></span>
      <button class="primary" id="btn-create" title="Create a virtual machine or a container">${icon('plus')}<span class="lbl">Create</span></button>
      <button class="icon" id="btn-theme" title="Toggle dark mode">${icon(document.documentElement.dataset.theme === 'dark' ? 'sun' : 'moon')}</button>
      <div class="menu">
        <button id="btn-user">${S.user} ${icon('down')}</button>
        <div class="menu-list" id="user-menu" hidden>
          <button data-href="#/settings">${icon('settings')} Settings</button>
          <button id="btn-logout">${icon('logout')} Log out</button>
        </div>
      </div>
    </header>
    <nav class="sidebar" id="sidebar"></nav>
    <main class="main" id="main"></main>
  </div>`);
  $('#btn-create').onclick = () => createWizard();
  $('#menu-btn').onclick = () => $('#sidebar').classList.toggle('open');
  $('#btn-theme').onclick = () => {
    const t = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
    document.documentElement.dataset.theme = t;
    try { localStorage.setItem('myvirt-theme', t); } catch (e) { /* ignore */ }
    setHTML($('#btn-theme'), icon(t === 'dark' ? 'sun' : 'moon'));
    $$('.chart').forEach(el => el._chart && lineChart(el, el._chart));
  };
  const um = $('#user-menu');
  $('#btn-user').onclick = e => { e.stopPropagation(); um.hidden = !um.hidden; };
  document.addEventListener('click', () => { um.hidden = true; });
  um.querySelector('[data-href]').onclick = () => go('#/settings', '');
  $('#btn-logout').onclick = async () => { try { await POST('/api/auth/logout'); } catch (e) { /* ignore */ } showLogin(); };
  renderNav();
}

function renderNav() {
  const nav = $('#sidebar');
  if (!nav) return;
  const h = location.hash || '#/';
  const linked = S.nodes.filter(n => n.manage);
  const a = (href, ico, label, meta = '', extra = '') => {
    const root = /^#\/(@[0-9a-f]+\/)?$/.test(href);
    const active = root ? h === href || (href === '#/' && (h === '#' || h === '')) : (h === href || h.startsWith(href + '/'));
    return html`<a href="${href}" class="${active ? 'active' : ''} ${extra}">${ico}<span class="name">${label}</span>${meta ? html`<span class="meta">${meta}</span>` : ''}</a>`;
  };
  const machine = v => a(guestLink(v), html`<span class="dot ${v.state}"></span>`, v.name,
    [v.type === 'ct' ? 'CT' : '', v.state === 'running' && v.cpu !== null && v.cpu !== undefined ? v.cpu.toFixed(0) + '%' : ''].filter(Boolean).join(' · '), 'vm-link');
  const count = list => `${list.filter(v => v.state === 'running').length}/${list.length}`;
  const servers = [{ id: '', online: true }, ...linked];
  const all = servers.flatMap(n => S.machines[n.id] || []);
  const none = html`<div class="muted small" style="padding:4px 12px">None yet</div>`;
  const overview = html`${a(link('#/'), icon('dashboard'), 'Dashboard')}${a(link('#/uptime'), icon('uptime'), 'Uptime')}${a(link('#/tasks'), icon('tasks'), 'Tasks')}`;
  const pages = html`${a(link('#/storage'), icon('storage'), 'Storage')}${a(link('#/isos'), icon('disc'), 'ISO images')}${a(link('#/network'), icon('network'), 'Network')}
    ${a(link('#/backups'), icon('archive'), 'Backups')}${a(link('#/devices'), icon('usb'), 'Host devices')}`;
  setHTML(nav, linked.length ? html`<div class="nav">
    <div class="nav-section">Servers</div>
    ${servers.map(n => html`<a href="${link('#/', n.id)}" class="${n.id === S.node ? 'current' : ''}" title="${n.error || ''}"><span class="dot ${n.online ? 'running' : n.online === false ? 'crashed' : ''}"></span>
      <span class="name">${nodeName(n.id)}</span><span class="meta">${n.online === false ? 'offline' : count(S.machines[n.id] || [])}</span></a>`)}
    <div class="nav-section">Machines <span style="float:right">${count(all)}</span></div>
    ${servers.map(n => html`<div class="nav-group">${nodeName(n.id)}</div>${(S.machines[n.id] || []).length ? S.machines[n.id].map(machine) : none}`)}
    <div class="nav-section">${nodeName()}</div>
    ${overview}${pages}
    <div class="nav-section">MyVirt</div>
    ${a('#/servers', icon('server'), 'Linked servers')}${a('#/settings', icon('settings'), 'Settings')}
  </div>` : html`<div class="nav">
    <div class="nav-section">Datacenter</div>
    ${overview}
    <div class="nav-section">Machines <span style="float:right">${count(all)}</span></div>
    ${all.length ? all.map(machine) : none}
    <div class="nav-section">${nodeName()}</div>
    ${pages}${a('#/servers', icon('server'), 'Linked servers')}${a('#/settings', icon('settings'), 'Settings')}
  </div>`);
  nav.onclick = e => { if (e.target.closest('a')) nav.classList.remove('open'); };
  const nn = $('#node-name');
  if (nn) { nn.textContent = nodeName(); nn.classList.toggle('remote', !!S.node); }
}

async function fetchMachines(node) {
  const [vms, cts] = await Promise.all([GET('/api/vms', node), GET('/api/containers', node)]);
  return [...vms, ...cts.containers].map(v => ({ ...v, node })).sort((x, y) => x.name.localeCompare(y.name, undefined, { numeric: true }));
}
let navTick = 0;
async function refreshVMs(everywhere = false) {
  const others = everywhere === true || navTick++ % 3 === 0;  // other servers less often
  const get = async node => { try { S.machines[node] = await fetchMachines(node); } catch (e) { /* shown elsewhere */ } };
  if (others) { try { S.nodes = await GET('/api/nodes'); } catch (e) { /* shown elsewhere */ } }
  await Promise.all([get(''), ...S.nodes.filter(n => n.manage && n.online !== false && (others || n.id === S.node)).map(n => get(n.id))]);
  S.vms = S.machines[S.node] || [];
  renderNav();
}

async function route() {
  const main = $('#main');
  if (!main) return;
  clearTimers();
  main.onclick = null; main.onchange = null;
  const token = ++S.token;
  const alive = () => token === S.token;
  const parts = (location.hash || '#/').replace(/^#\/?/, '').split('/').filter(Boolean).map(decodeURIComponent);
  const node = (parts[0] || '').startsWith('@') ? parts.shift().slice(1) : '';
  if (node !== S.node) {  // an open dialog belongs to the server it was opened for
    [...openDialogs].forEach(close => close(null));
    S.node = node;
    S.vms = S.machines[node] || [];
  }
  renderNav();
  setHTML(main, html`<div class="muted">Loading…</div>`);
  try {
    switch (parts[0] || 'dashboard') {
      case 'dashboard': await viewDashboard(main, alive); break;
      case 'uptime': await viewUptime(main, alive); break;
      case 'vm': await viewVM(main, alive, parts[1], parts[2] || 'summary'); break;
      case 'storage': parts[1] ? await viewPool(main, alive, parts[1]) : await viewStorage(main, alive); break;
      case 'isos': await viewIsos(main, alive); break;
      case 'ct': await viewCT(main, alive, parts[1], parts[2] || 'summary'); break;
      case 'network': parts[1] ? await viewNet(main, alive, parts[1]) : await viewNetwork(main, alive); break;
      case 'backups': await viewBackups(main, alive); break;
      case 'servers': await viewServers(main, alive); break;
      case 'devices': await viewDevices(main, alive); break;
      case 'tasks': await viewTasks(main, alive); break;
      case 'settings': await viewSettings(main, alive); break;
      default: setHTML(main, html`<div class="notice">Page not found.</div>`);
    }
  } catch (e) {
    if (alive()) setHTML(main, html`<div class="notice bad">${e.message}</div>`);
  }
  main.scrollTop = 0;
}
window.addEventListener('hashchange', route);
window.addEventListener('beforeunload', e => {
  if (uploads.some(u => u.status === 'uploading')) { e.preventDefault(); e.returnValue = ''; }
});

// =====================================================================
// Dashboard
// =====================================================================
const EVENT_LABEL = {
  vm_started: 'started', vm_stopped: 'stopped', vm_crashed: 'crashed', vm_paused: 'paused', vm_resumed: 'resumed',
  vm_defined: 'configuration changed', vm_undefined: 'removed', vm_deleted: 'deleted', vm_cloned: 'cloned',
  disk_resized: 'disk resized', usb_attached: 'USB device attached', usb_detached: 'USB device detached',
  pci_attached: 'PCI device attached', login: 'login', login_failed: 'failed login', service_started: 'MyVirt service started',
  password_changed: 'password changed', vm_firmware_repaired: 'firmware repaired',
  disk_attached: 'physical disk attached', snapshot_created: 'snapshot taken', snapshot_reverted: 'back at snapshot', snapshot_deleted: 'snapshot deleted',
  backup_done: 'backed up', backup_failed: 'backup failed', backup_restored: 'restored from backup',
  ct_created: 'container created', ct_deleted: 'container deleted',
  vm_moved: 'moved', vm_copied: 'copied', vm_received: 'received',
  network_created: 'network created', network_changed: 'network changed', network_deleted: 'network deleted',
  firewall_changed: 'firewall changed', firewall_failed: 'firewall could not be applied', firewall_restored: 'firewall restored',
  port_forward_added: 'port forward added', port_forward_removed: 'port forward removed',
  server_linked: 'server linked', server_unlinked: 'server unlinked', server_networks: 'network connection to linked server',
};
const eventList = events => events.length ? html`<ul class="events">${events.map(e => html`<li><time title="${fmtTime(e.ts)}">${fmtAgo(e.ts)}</time>
  <span><b>${e.name || ''}</b> ${EVENT_LABEL[e.kind] || e.kind}${e.detail ? html` <span class="muted">– ${e.detail}</span>` : ''}</span></li>`)}</ul>`
  : html`<div class="empty">No events yet</div>`;

async function viewDashboard(main, alive) {
  let range = '1h';
  setHTML(main, html`
    <div class="page-head"><h1>Dashboard</h1><div class="actions"><span class="muted small" id="dash-updated"></span></div></div>
    <div class="stack">
      <div id="dash-problems" class="stack" hidden></div>
      <div class="grid cols-4" id="dash-stats"></div>
      <div class="grid cols-2">
        <div class="card"><div class="card-head"><h3>Host</h3></div><div class="card-body" id="dash-host"></div></div>
        <div class="card"><div class="card-head"><h3>Storage</h3><a href="${link('#/storage')}" class="small">Manage</a></div><div class="card-body stack" id="dash-storage"></div></div>
      </div>
      <div class="row"><h2 class="grow">Host performance</h2><span id="dash-range"></span></div>
      <div class="grid cols-2">${chartCard('h-cpu', 'CPU usage')}${chartCard('h-mem', 'Memory usage')}${chartCard('h-net', 'Network traffic (physical NICs)')}${chartCard('h-disk', 'Disk I/O')}</div>
      <div class="grid cols-2">
        <div class="card"><div class="card-head"><h3>Machines</h3><a href="${link('#/uptime')}" class="small">Uptime report</a></div><div class="card-body flush table-wrap" id="dash-vms"></div></div>
        <div class="card"><div class="card-head"><h3>Recent events</h3></div><div class="card-body" id="dash-events"></div></div>
      </div>
    </div>`);

  async function load() {
    const d = await GET('/api/dashboard');
    if (!alive()) return;
    if (!S.node && S.hostname !== d.host.hostname) { S.hostname = d.host.hostname; renderNav(); }
    const h = d.host, cur = h.current || {};
    const probs = $('#dash-problems'), plist = d.problems || [];
    probs.hidden = !plist.length;
    setHTML(probs, html`${plist.map(p => html`<div class="notice bad">${p}</div>`)}`);
    setHTML($('#dash-stats'), html`
      <div class="card stat"><div class="label">CPU</div><div class="value">${fmtPct(cur.cpu)}</div><div class="sub">${h.cpus} threads · load ${h.load.map(x => x.toFixed(2)).join(' ')}</div></div>
      <div class="card stat"><div class="label">Memory</div><div class="value">${fmtPct(h.mem_used / h.mem_total * 100, 0)}</div><div class="sub">${fmtBytes(h.mem_used)} of ${fmtBytes(h.mem_total)}</div></div>
      <div class="card stat"><div class="label">Machines</div><div class="value">${d.vms.running} <span class="muted" style="font-size:16px">/ ${d.vms.total} running</span></div><div class="sub">${d.vms.containers ? `${d.vms.total - d.vms.containers} VMs, ${d.vms.containers} containers · ` : ''}${d.vms.vcpus_allocated} vCPUs · ${fmtBytes(d.vms.mem_allocated)} RAM assigned</div></div>
      <div class="card stat"><div class="label">Host uptime</div><div class="value">${fmtDur(h.uptime)}</div><div class="sub">since ${fmtTime(Date.now() / 1000 - h.uptime)}</div></div>`);
    setHTML($('#dash-host'), html`<dl class="kv">
      <dt>Hostname</dt><dd>${h.hostname}</dd>
      <dt>OS</dt><dd>${h.os}</dd>
      <dt>Kernel</dt><dd>${h.kernel}</dd>
      <dt>CPU</dt><dd>${h.cpu_model} (${h.cores} cores / ${h.cpus} threads)</dd>
      <dt>KVM</dt><dd>${h.kvm ? html`<span class="badge ok">available</span>` : html`<span class="badge bad">missing – enable VT-x/AMD-V in BIOS</span>`}</dd>
      <dt>IOMMU</dt><dd>${h.iommu ? html`<span class="badge ok">enabled</span>` : html`<span class="badge">disabled</span> <span class="muted small">(needed only for PCI passthrough)</span>`}</dd>
      <dt>Swap</dt><dd>${fmtBytes(h.swap_used)} / ${fmtBytes(h.swap_total)}</dd>
      <dt>Versions</dt><dd class="small">MyVirt ${d.version} · libvirt ${h.libvirt} · QEMU ${h.qemu}</dd>
    </dl>`);
    setHTML($('#dash-storage'), html`
      ${d.pools.filter(p => p.active).map(p => html`<div><div class="row"><b>${p.name}</b><span class="muted small mono">${p.path}</span></div>${usageBar(p.allocation, p.capacity)}</div>`)}
      ${d.filesystems.length ? html`<div class="muted small" style="margin-top:4px">Filesystems</div>` : ''}
      ${d.filesystems.map(f => html`<div><div class="row"><b class="mono">${f.mount}</b><span class="muted small">${f.device} · ${f.fstype}</span></div>${usageBar(f.used, f.total)}</div>`)}`);
    const vms = d.vms.list;
    setHTML($('#dash-vms'), vms.length ? html`<table class="tbl"><thead><tr><th>Name</th><th>Status</th><th>Uptime</th><th class="right">CPU</th><th>Memory</th></tr></thead><tbody>
      ${vms.map(v => html`<tr class="clickable" data-go="${guestLink({ ...v, node: S.node })}"><td><b>${v.name}</b>${v.type === 'ct' ? html` <span class="muted small">CT</span>` : ''}</td><td>${badge(v.state)}</td><td class="nowrap">${fmtDur(v.uptime)}</td>
        <td class="right nowrap">${v.state === 'running' ? fmtPct(v.cpu) : '–'}</td>
        <td>${v.state === 'running' && v.mem_total ? usageBar(v.mem_used || 0, v.mem_total) : html`<span class="muted">${fmtMiB(v.memory_mb)}</span>`}</td></tr>`)}
      </tbody></table>` : html`<div class="empty">No machines yet. <a href="#" id="dash-create">Create the first one</a></div>`);
    const dc = $('#dash-create'); if (dc) dc.onclick = e => { e.preventDefault(); createWizard(); };
    setHTML($('#dash-events'), eventList(d.events));
    $('#dash-updated').textContent = 'Updated ' + new Date().toLocaleTimeString();
  }
  async function loadCharts() {
    const rows = await GET('/api/metrics/host?range=' + range);
    if (!alive()) return;
    setHTML($('#dash-range'), rangeButtons(range));
    drawMetricCharts('h', rows, { host: true });
  }
  main.onclick = e => {
    const r = e.target.closest('[data-range]');
    if (r) { range = r.dataset.range; loadCharts(); return; }
    const tr = e.target.closest('[data-go]');
    if (tr) location.hash = tr.dataset.go;
  };
  await Promise.all([load(), loadCharts()]);
  every(10000, () => load().catch(() => {}));
  every(30000, () => loadCharts().catch(() => {}));
}

// =====================================================================
// Uptime
// =====================================================================
async function viewUptime(main, alive) {
  let range = '24h';
  setHTML(main, html`<div class="page-head"><h1>Uptime</h1><div class="actions" id="up-range"></div></div><div id="up-body" class="stack"></div>`);
  const barHtml = (bars, start, seg) => html`<div class="ubars">${bars.map((v, i) => {
    const from = new Date((start + i * seg) * 1000), to = new Date((start + (i + 1) * seg) * 1000);
    const cls = v === null ? '' : v >= 0.999 ? 'up' : v > 0 ? 'part' : 'down';
    const label = `${from.toLocaleString()} – ${to.toLocaleTimeString()}: ${v === null ? 'no data' : (v * 100).toFixed(1) + ' % up'}`;
    return html`<span class="${cls}" title="${label}"></span>`;
  })}</div>`;
  const pct = v => (v === null || v === undefined ? '–' : (v * 100).toFixed(v >= 0.9999 ? 0 : 2) + ' %');
  async function load() {
    const d = await GET('/api/metrics/uptime?range=' + range);
    if (!alive()) return;
    setHTML($('#up-range'), rangeButtons(range, ['24h', '7d', '30d']));
    setHTML($('#up-body'), html`
      <div class="notice info small">Bars show the share of time each machine was running per slot (${fmtDur(d.segment_seconds)} each). Grey = no data (it did not exist yet, or the host/MyVirt was off).
        Enable <b>Start at boot</b> in the options of a machine so it comes back automatically after a host reboot.</div>
      <div class="card"><div class="card-head"><h3>Host & MyVirt service</h3></div>
        <div class="uptime-row"><div><b>${nodeName()}</b><div class="muted small">monitoring active</div></div>${barHtml(d.host.bars, d.start, d.segment_seconds)}<div class="right"><b>${pct(d.host.availability)}</b></div></div>
      </div>
      <div class="card"><div class="card-head"><h3>Machines</h3></div>
        ${d.vms.length ? d.vms.map(v => html`<div class="uptime-row">
          <div><a href="${guestLink({ ...v, node: S.node })}"><b>${v.name}</b></a><div class="small row" style="gap:6px">${badge(v.state)} ${v.uptime ? html`<span class="muted">up ${fmtDur(v.uptime)}</span>` : ''}${v.autostart ? html`<span class="muted" title="Starts automatically when the host boots">· autostart</span>` : ''}</div></div>
          ${barHtml(v.bars, d.start, d.segment_seconds)}
          <div class="right"><b>${pct(v.availability)}</b></div></div>`) : html`<div class="empty">No machines</div>`}
      </div>`);
  }
  main.onclick = e => { const r = e.target.closest('[data-range]'); if (r) { range = r.dataset.range; load(); } };
  await load();
  every(60000, () => load().catch(() => {}));
}

// =====================================================================
// VM view
// =====================================================================
async function viewVM(main, alive, uuid, tab) {
  let vm = await GET(`/api/vms/${uuid}`);
  if (!alive()) return;
  let range = '1h';
  const tabs = [['summary', 'Summary'], ['console', 'Console'], ['hardware', 'Hardware'], ['snapshots', 'Snapshots'], ['backups', 'Backups'], ['firewall', 'Firewall'], ['options', 'Options']];
  setHTML(main, html`
    <div class="page-head"><h1 id="vm-title"></h1><div class="actions" id="vm-actions"></div></div>
    <div class="tabs">${tabs.map(([k, l]) => html`<a href="${link(`#/vm/${uuid}/${k}`)}" class="${k === tab ? 'active' : ''}">${l}</a>`)}</div>
    <div id="vm-pending" style="margin-bottom:14px" hidden></div>
    <div id="vm-tab"></div>`);
  const body = $('#vm-tab');

  function header() {
    setHTML($('#vm-title'), html`${icon('vm')} ${vm.name} ${badge(vm.state)}`);
    const st = vm.state;
    const btns = [];
    if (st === 'stopped' || st === 'crashed' || st === 'unknown') btns.push(html`<button class="ok" data-power="start">${icon('play')} Start</button>`);
    if (st === 'running') btns.push(html`<button data-power="shutdown">${icon('power')} Shut down</button>`, html`<button data-power="reboot">${icon('refresh')} Reboot</button>`, html`<button data-power="pause">${icon('pause')} Pause</button>`);
    if (st === 'paused') btns.push(html`<button class="ok" data-power="resume">${icon('play')} Resume</button>`);
    if (st !== 'stopped') btns.push(html`<button class="danger" data-power="stop">${icon('stop')} Stop</button>`);
    if (st === 'running') btns.push(html`<button data-power="reset" title="Hard reset">${icon('refresh')} Reset</button>`);
    btns.push(html`<button data-act="open-console" ${raw(st === 'running' ? '' : 'disabled')}>${icon('external')} Console</button>`);
    btns.push(html`<div class="menu"><button class="icon" data-act="more" title="More">${icon('more')}</button>
      <div class="menu-list" id="vm-more" hidden>
        <button data-act="clone">${icon('copy')} Clone…</button>
        <button data-act="move">${icon('move')} Move or copy to a server…</button>
        <button data-act="delete" class="danger">${icon('trash')} Delete…</button>
      </div></div>`);
    setHTML($('#vm-actions'), html`${btns}`);
    const pend = $('#vm-pending');
    pend.hidden = !vm.pending_restart && !vm.state_reason;
    setHTML(pend, html`<div class="stack">
      ${vm.state_reason ? html`<div class="notice bad">${vm.state_reason}</div>` : ''}
      ${vm.pending_restart ? html`<div class="notice warn">Hardware changes are pending. They take effect after the VM is <b>shut down and started again</b> (a reboot inside the guest is not enough).</div>` : ''}</div>`);
  }

  async function reload() {
    vm = await GET(`/api/vms/${uuid}`);
    if (!alive()) return;
    header();
  }

  async function power(action) {
    if (action === 'stop' && !(await confirmDialog('Force stop', html`Force stop <b>${vm.name}</b>? This is like pulling the power plug and may cause data loss. Use <b>Shut down</b> for a clean shutdown.`, { okLabel: 'Force stop', danger: true }))) return;
    if (action === 'reset' && !(await confirmDialog('Hard reset', html`Hard-reset <b>${vm.name}</b>? Unsaved data in the guest is lost.`, { okLabel: 'Reset', danger: true }))) return;
    const msgs = { start: 'Starting', shutdown: 'Shutdown signal sent to', reboot: 'Reboot signal sent to', stop: 'Stopped', reset: 'Reset', pause: 'Paused', resume: 'Resumed' };
    const r = await run(() => POST(`/api/vms/${uuid}/power/${action}`), `${msgs[action]} ${vm.name}`);
    if (r) { await reload(); refreshVMs(); if (tab === 'console' || tab === 'summary') renderTab(); }
  }

  async function renderTab() {
    if (tab === 'summary') return tabSummary();
    if (tab === 'console') return tabConsole();
    if (tab === 'hardware') return tabHardware();
    if (tab === 'options') return tabOptions();
    if (tab === 'snapshots') return tabSnapshots(body, alive, vm, `/api/vms/${uuid}`, () => { reload(); refreshVMs(); });
    if (tab === 'backups') return tabGuestBackups(body, alive, vm);
    if (tab === 'firewall') return tabFirewall(body, alive, vm);
  }

  // ---------------- summary
  function summaryCards() {
    const s = vm.stats || {};
    const running = vm.state === 'running';
    return html`
      <div class="card stat"><div class="label">Status</div><div class="value" style="font-size:20px">${badge(vm.state)}</div><div class="sub">${vm.autostart ? 'Starts at boot' : 'Manual start'}</div></div>
      <div class="card stat"><div class="label">Uptime</div><div class="value">${running ? fmtDur(vm.uptime) : '–'}</div><div class="sub">${running ? (vm.uptime ? 'since ' + fmtTime(Date.now() / 1000 - vm.uptime) : 'measuring…') : 'not running'}</div></div>
      <div class="card stat"><div class="label">CPU</div><div class="value">${running ? fmtPct(s.cpu) : '–'}</div><div class="sub">${vm.vcpus} vCPU${vm.vcpus > 1 ? 's' : ''}</div></div>
      <div class="card stat"><div class="label">Memory</div><div class="value">${running && s.mem_total ? fmtPct(s.mem_used / s.mem_total * 100, 0) : '–'}</div><div class="sub">${running && s.mem_total ? fmtBytes(s.mem_used) + ' of ' : ''}${fmtMiB(vm.memory_mb)}</div></div>`;
  }
  async function tabSummary() {
    const disks = vm.disks.filter(d => d.device === 'disk');
    setHTML(body, html`<div class="stack">
      <div class="grid cols-4" id="vm-cards">${summaryCards()}</div>
      <div class="grid cols-2">
        <div class="card"><div class="card-head"><h3>Details</h3></div><div class="card-body"><dl class="kv">
          <dt>OS type</dt><dd>${OS_LABEL[vm.os_type] || vm.os_type}</dd>
          <dt>Firmware</dt><dd>${FW_LABEL[vm.firmware] || vm.firmware}${vm.tpm ? ' · TPM 2.0' : ''}</dd>
          <dt>Disks</dt><dd>${disks.length ? disks.map(d => html`<div>${d.target}: ${fmtBytes(d.capacity)} <span class="muted small">(${fmtBytes(d.allocation)} used on host)</span></div>`) : '–'}</dd>
          <dt>Network</dt><dd>${vm.nics.length ? vm.nics.map(n => html`<div class="mono">${n.mac} <span class="muted">→ ${n.source}</span></div>`) : '–'}</dd>
          <dt>IP addresses</dt><dd id="vm-ips">${vm.ips.length ? vm.ips.map(i => html`<div class="mono">${i.addrs.join(', ')} <span class="muted">(${i.name})</span></div>`) : html`<span class="muted">${vm.state === 'running' ? 'unknown – install qemu-guest-agent in the guest' : '–'}</span>`}</dd>
          <dt>USB passthrough</dt><dd>${vm.usb.length ? vm.usb.map(u => u.name).join(', ') : '–'}</dd>
          <dt>Created</dt><dd>${fmtTime(vm.created)}</dd>
          <dt>UUID</dt><dd class="mono small">${vm.uuid}</dd>
        </dl></div></div>
        <div class="card"><div class="card-head"><h3>Notes</h3><button class="sm" data-act="edit-notes">Edit</button></div>
          <div class="card-body">${vm.description ? html`<div style="white-space:pre-wrap">${vm.description}</div>` : html`<span class="muted">No notes. Use this to document what the VM is for, credentials location, etc.</span>`}</div></div>
      </div>
      <div class="row"><h2 class="grow">Performance</h2><span id="vm-range"></span></div>
      <div class="grid cols-2">${chartCard('v-cpu', 'CPU usage')}${chartCard('v-mem', 'Memory usage')}${chartCard('v-net', 'Network traffic')}${chartCard('v-disk', 'Disk I/O')}</div>
    </div>`);
    await loadCharts();
  }
  async function loadCharts() {
    const rows = await GET(`/api/metrics/vm/${uuid}?range=${range}`);
    if (!alive() || tab !== 'summary') return;
    setHTML($('#vm-range'), rangeButtons(range));
    drawMetricCharts('v', rows);
  }

  // ---------------- console
  function tabConsole() {
    if (vm.state !== 'running' && vm.state !== 'paused') {
      setHTML(body, html`<div class="notice">The VM is not running. <button class="ok" data-power="start">${icon('play')} Start</button></div>`);
      return;
    }
    setHTML(body, html`<iframe class="console-frame" src="/console?vm=${encodeURIComponent(uuid)}&node=${S.node}&embed=1" title="Console" allow="clipboard-read; clipboard-write; fullscreen" allowfullscreen></iframe>`);
  }

  // ---------------- hardware
  function tabHardware() {
    const rows = [];
    const row = (label, value, actions = '') => html`<tr><td class="nowrap"><b>${label}</b></td><td>${value}</td><td class="actions">${actions}</td></tr>`;
    rows.push(row('Memory', fmtMiB(vm.memory_mb), html`<button class="sm" data-act="edit-mem">Edit</button>`));
    rows.push(row('Processors', `${vm.vcpus} vCPU${vm.vcpus > 1 ? 's' : ''} (host CPU model)`, html`<button class="sm" data-act="edit-cpu">Edit</button>`));
    rows.push(row('Firmware', html`${FW_LABEL[vm.firmware] || vm.firmware} <span class="muted small">· machine ${vm.machine}</span>`));
    if (vm.tpm) rows.push(row('TPM', 'TPM 2.0 (emulated, swtpm)'));
    for (const d of vm.disks) {
      if (d.device === 'cdrom') {
        const iso = d.path ? d.path.split('/').pop() : null;
        rows.push(row(`CD/DVD (${d.target})`, iso ? html`<span class="mono">${iso}</span>` : html`<span class="muted">empty</span>`,
          html`<button class="sm" data-act="cd-change" data-target="${d.target}">Change ISO</button>
            ${iso ? html`<button class="sm" data-act="cd-eject" data-target="${d.target}">Eject</button>` : ''}
            <button class="sm danger" data-act="disk-remove" data-target="${d.target}" data-kind="cdrom">Remove</button>`));
      } else {
        rows.push(d.physical ? row(`Physical disk (${d.target})`, html`<div>${d.capacity ? fmtBytes(d.capacity) : ''} <span class="muted small">· ${d.bus} · the whole disk belongs to this VM</span> ${d.present ? '' : html`<span class="badge bad">not connected</span>`}</div><div class="mono muted small">${(d.path || '').split('/').pop()}</div>`,
          html`<button class="sm danger" data-act="disk-remove" data-target="${d.target}" data-kind="physical">Detach</button>`)
          : row(`Hard disk (${d.target})`, html`<div>${fmtBytes(d.capacity)} <span class="muted small">· ${d.bus} · ${d.format || ''}${d.pool ? ' · pool ' + d.pool : ''}</span></div><div class="mono muted small">${d.path || ''}</div>`,
          html`<button class="sm" data-act="disk-resize" data-target="${d.target}" data-cap="${d.capacity || 0}">Resize</button>
            <button class="sm danger" data-act="disk-remove" data-target="${d.target}" data-kind="disk">Detach</button>`));
      }
    }
    for (const n of vm.nics) {
      rows.push(row('Network', html`<span class="mono">${n.mac}</span> <span class="muted small">· ${n.type} ${n.source} · ${n.model}${n.tap ? ' · ' + n.tap : ''}</span>`,
        html`<button class="sm" data-act="nic-change" data-mac="${n.mac}" data-net="${n.type}:${n.source}">Change network</button>
          <button class="sm danger" data-act="nic-remove" data-mac="${n.mac}">Remove</button>`));
    }
    for (const u of vm.usb) {
      rows.push(row('USB device', html`${u.name} <span class="mono muted small">${u.id}</span> ${u.present ? '' : html`<span class="badge warn">not plugged in</span>`}`,
        html`<button class="sm danger" data-act="usb-remove" data-id="${u.id}">Remove</button>`));
    }
    for (const p of vm.pci) {
      rows.push(row('PCI device', html`<span class="mono">${p.address}</span>`, html`<button class="sm danger" data-act="pci-remove" data-addr="${p.address}">Remove</button>`));
    }
    setHTML(body, html`<div class="card">
      <div class="card-head"><h3>Hardware</h3>
        <div class="row">
          <button class="sm" data-act="add-disk">${icon('plus')} Hard disk</button>
          <button class="sm" data-act="add-physical">${icon('plus')} Physical disk</button>
          <button class="sm" data-act="add-cd">${icon('plus')} CD/DVD</button>
          <button class="sm" data-act="add-nic">${icon('plus')} Network</button>
          <button class="sm" data-act="add-usb">${icon('plus')} USB device</button>
          <button class="sm" data-act="add-pci">${icon('plus')} PCI device</button>
        </div></div>
      <div class="card-body flush table-wrap"><table class="tbl"><tbody>${rows}</tbody></table></div></div>`);
  }

  // ---------------- options
  function tabOptions() {
    const bootItems = [
      ...vm.disks.map(d => ({ key: 'disk:' + d.target, label: (d.device === 'cdrom' ? 'CD/DVD ' : 'Hard disk ') + d.target + (d.device === 'cdrom' && d.path ? ' (' + d.path.split('/').pop() + ')' : ''), order: d.boot_order })),
      ...vm.nics.map(n => ({ key: 'net:' + n.mac, label: 'Network (PXE) ' + n.mac, order: n.boot_order })),
    ];
    bootItems.sort((a, b) => (a.order ?? 99) - (b.order ?? 99));
    bootItems.forEach(b => { b.on = b.order !== null && b.order !== undefined; });
    setHTML(body, html`<div class="grid cols-2">
      <div class="card"><div class="card-head"><h3>General</h3></div><div class="card-body"><form id="opt-form" class="stack">
        <div class="form-grid">
          ${fieldHtml({ name: 'name', label: 'Name', value: vm.name, hint: vm.state !== 'stopped' ? 'Renaming requires the VM to be stopped' : '' })}
          ${fieldHtml({ name: 'os_type', label: 'OS type', type: 'select', value: vm.os_type, options: Object.entries(OS_LABEL).map(([value, label]) => ({ value, label })) })}
          ${fieldHtml({ name: 'description', label: 'Notes', type: 'textarea', value: vm.description, full: true })}
          ${fieldHtml({ name: 'autostart', label: 'Start at boot – start this VM automatically when the host boots', type: 'checkbox', value: vm.autostart, full: true })}
        </div>
        <div><button class="primary" type="submit">Save</button></div>
      </form></div></div>
      <div class="card"><div class="card-head"><h3>Boot order</h3></div><div class="card-body stack">
        <div class="order-list" id="boot-list"></div>
        <div class="muted small">Tick the devices the VM may boot from; the first one wins. After installing the OS, move the hard disk to the top or eject the ISO.</div>
        <div><button class="primary" data-act="save-boot">Save boot order</button></div>
      </div></div>
    </div>`);
    const list = $('#boot-list');
    const draw = () => setHTML(list, html`${bootItems.map((b, i) => html`<div class="order-item ${b.on ? '' : 'off'}">
      <span class="num">${bootItems.filter(x => x.on).indexOf(b) + 1}</span>
      <input type="checkbox" data-boot-on="${i}" ${raw(b.on ? 'checked' : '')}>
      <span class="grow">${b.label}</span>
      <button type="button" class="sm icon" data-boot-up="${i}" ${raw(i === 0 ? 'disabled' : '')}>${icon('up')}</button>
      <button type="button" class="sm icon" data-boot-down="${i}" ${raw(i === bootItems.length - 1 ? 'disabled' : '')}>${icon('down')}</button></div>`)}`);
    draw();
    list.onclick = e => {
      const up = e.target.closest('[data-boot-up]'), dn = e.target.closest('[data-boot-down]');
      if (up) { const i = +up.dataset.bootUp; [bootItems[i - 1], bootItems[i]] = [bootItems[i], bootItems[i - 1]]; draw(); }
      if (dn) { const i = +dn.dataset.bootDown; [bootItems[i + 1], bootItems[i]] = [bootItems[i], bootItems[i + 1]]; draw(); }
    };
    list.onchange = e => { const c = e.target.closest('[data-boot-on]'); if (c) { bootItems[+c.dataset.bootOn].on = c.checked; draw(); } };
    body._saveBoot = async () => {
      const r = await run(() => PUT(`/api/vms/${uuid}/boot`, { order: bootItems.filter(b => b.on).map(b => b.key) }), 'Boot order saved');
      if (r) await reload();
    };
    $('#opt-form').onsubmit = async e => {
      e.preventDefault();
      const el = n => e.target.elements.namedItem(n);
      const payload = { description: el('description').value, os_type: el('os_type').value, autostart: el('autostart').checked };
      if (el('name').value !== vm.name) payload.name = el('name').value;
      const r = await run(() => PUT(`/api/vms/${uuid}/config`, payload), 'Options saved');
      if (r) { await reload(); refreshVMs(); }
    };
  }

  // ---------------- hardware dialogs
  const isoOptions = async (withEmpty = true) => {
    const list = await GET('/api/isos');
    return [...(withEmpty ? [{ value: '', label: '(empty)' }] : []), ...list.map(i => ({ value: i.name, label: `${i.name} (${fmtBytes(i.size)})` }))];
  };

  async function hwAction(act, el) {
    const t = el.dataset.target;
    const after = async r => { if (r) { await reload(); renderTab(); } };
    switch (act) {
      case 'edit-mem':
        return after(await formModal({
          title: 'Memory', intro: 'Applied the next time the VM is started.',
          fields: [{ name: 'memory_mb', label: 'Memory (MiB)', type: 'number', value: vm.memory_mb, min: 128, step: 128, hint: '1024 MiB = 1 GiB' }],
          onSubmit: v => PUT(`/api/vms/${uuid}/config`, { memory_mb: v.memory_mb }).then(r => { toast('Memory updated', 'ok'); return r; }),
        }));
      case 'edit-cpu':
        return after(await formModal({
          title: 'Processors', intro: 'Applied the next time the VM is started.',
          fields: [{ name: 'vcpus', label: 'Virtual CPUs', type: 'number', value: vm.vcpus, min: 1, max: 512 }],
          onSubmit: v => PUT(`/api/vms/${uuid}/config`, { vcpus: v.vcpus }).then(r => { toast('CPU count updated', 'ok'); return r; }),
        }));
      case 'disk-resize': {
        const cur = +el.dataset.cap / 1073741824;
        return after(await formModal({
          title: `Resize disk ${t}`, intro: 'Disks can only grow. Afterwards, extend the partition/filesystem inside the guest (works while running).',
          fields: [{ name: 'size_gb', label: 'New size (GiB)', type: 'number', value: Math.ceil(cur) + 10, min: Math.ceil(cur), step: 1, hint: `Current: ${cur.toFixed(1)} GiB` }],
          onSubmit: v => POST(`/api/vms/${uuid}/disks/${t}/resize`, { size_gb: v.size_gb }).then(r => { toast('Disk resized', 'ok'); return r; }),
        }));
      }
      case 'disk-remove': {
        const isCd = el.dataset.kind === 'cdrom', isPhysical = el.dataset.kind === 'physical';
        if (isPhysical) {
          if (!(await confirmDialog(`Detach physical disk ${t}`, 'The VM loses the disk; the data on it stays untouched and the server can use it again.', { okLabel: 'Detach', danger: true }))) return;
          return after(await run(() => DEL(`/api/vms/${uuid}/disks/${t}`), 'Detached'));
        }
        return after(await formModal({
          title: isCd ? `Remove CD/DVD drive ${t}` : `Detach disk ${t}`, okLabel: isCd ? 'Remove' : 'Detach', danger: true,
          intro: isCd ? 'The drive is removed from the VM configuration.' : 'The disk is detached from the VM. You can keep the image file in its storage pool or delete it permanently.',
          fields: isCd ? [] : [{ name: 'del', label: 'Also delete the disk image permanently', type: 'checkbox', value: false, full: true }],
          onSubmit: v => DEL(`/api/vms/${uuid}/disks/${t}?delete_volume=${v.del ? 'true' : 'false'}`).then(r => { toast('Removed', 'ok'); return showNote(r); }),
        }));
      }
      case 'cd-change':
        return after(await formModal({
          title: `Insert ISO into ${t}`, fields: [{ name: 'iso', label: 'ISO image', type: 'select', value: '', options: await isoOptions(), full: true, hint: 'Upload more images on the ISO images page' }],
          onSubmit: v => PUT(`/api/vms/${uuid}/cdroms/${t}`, { iso: v.iso || null }).then(r => { toast(v.iso ? 'ISO inserted' : 'Ejected', 'ok'); return r; }),
        }));
      case 'cd-eject':
        return after(await run(() => PUT(`/api/vms/${uuid}/cdroms/${t}`, { iso: null }), 'Ejected'));
      case 'add-cd':
        return after(await formModal({
          title: 'Add CD/DVD drive', intro: 'SATA drives cannot be hot-plugged; if the VM is running the drive appears after the next start.',
          fields: [{ name: 'iso', label: 'ISO image', type: 'select', value: '', options: await isoOptions(), full: true }],
          onSubmit: v => POST(`/api/vms/${uuid}/cdroms`, { iso: v.iso || null }).then(r => { toast('Drive added', 'ok'); return r; }),
        }));
      case 'add-disk': {
        const pools = (await GET('/api/storage/pools')).filter(p => p.active && p.name !== 'myvirt-isos');
        return after(await formModal({
          title: 'Add hard disk', wide: true,
          fields: [
            { name: 'size_gb', label: 'Size (GiB)', type: 'number', value: 32, min: 1, step: 1 },
            { name: 'pool', label: 'Storage pool', type: 'select', value: 'myvirt-images', options: pools.map(p => ({ value: p.name, label: `${p.name} (${fmtBytes(p.available)} free)` })) },
            { name: 'bus', label: 'Bus', type: 'select', value: vm.os_type.startsWith('windows') ? 'sata' : 'virtio', options: BUS_OPTIONS },
          ],
          onSubmit: v => POST(`/api/vms/${uuid}/disks`, v).then(r => { toast(`Disk ${r.target} added`, 'ok'); return showNote(r); }),
        }));
      }
      case 'add-nic':
        return after(await formModal({
          title: 'Add network interface', wide: true,
          fields: [
            { name: 'network', label: 'Connect to', type: 'select', value: 'network:default', options: await networkOptions(), full: true },
            { name: 'model', label: 'Model', type: 'select', value: vm.os_type.startsWith('windows') ? 'e1000e' : 'virtio', options: NIC_MODELS, full: true },
          ],
          onSubmit: v => POST(`/api/vms/${uuid}/nics`, v).then(r => { toast('Network interface added', 'ok'); return r; }),
        }));
      case 'nic-change':
        return after(await formModal({
          title: 'Change network', wide: true, intro: 'The card keeps its MAC address. A running VM sees this like a cable that is plugged into another socket.',
          fields: [{ name: 'network', label: 'Connect to', type: 'select', value: el.dataset.net, options: await networkOptions(), full: true }],
          onSubmit: v => PUT(`/api/vms/${uuid}/nics/${el.dataset.mac}`, v).then(r => { toast('Network changed', 'ok'); return r; }),
        }));
      case 'add-physical': return after(await physicalDiskDialog(vm));
      case 'move': $('#vm-more').hidden = true; return moveDialog(vm);
      case 'nic-remove':
        if (!(await confirmDialog('Remove network interface', html`Remove interface <b class="mono">${el.dataset.mac}</b>?`, { okLabel: 'Remove', danger: true }))) return;
        return after(await run(() => DEL(`/api/vms/${uuid}/nics/${el.dataset.mac}`), 'Interface removed'));
      case 'add-usb': return after(await usbAttachDialog(vm));
      case 'usb-remove':
        if (!(await confirmDialog('Remove USB device', html`Detach USB device <b class="mono">${el.dataset.id}</b> from this VM?`, { okLabel: 'Remove', danger: true }))) return;
        return after(await run(() => DEL(`/api/vms/${uuid}/usb/${el.dataset.id}`), 'USB device removed'));
      case 'add-pci': return after(await pciAttachDialog(vm));
      case 'pci-remove':
        if (!(await confirmDialog('Remove PCI device', html`Remove PCI device <b class="mono">${el.dataset.addr}</b>?`, { okLabel: 'Remove', danger: true }))) return;
        return after(await run(() => DEL(`/api/vms/${uuid}/pci/${el.dataset.addr}`), 'PCI device removed'));
      case 'edit-notes':
        return after(await formModal({
          title: 'Notes', wide: true, fields: [{ name: 'description', label: 'Notes', type: 'textarea', value: vm.description, full: true }],
          onSubmit: v => PUT(`/api/vms/${uuid}/config`, v),
        }));
      case 'save-boot': return body._saveBoot && body._saveBoot();
      case 'open-console':
        window.open(`/console?vm=${encodeURIComponent(uuid)}&node=${S.node}`, 'console-' + uuid, 'width=1100,height=760');
        return;
      case 'more': { const m = $('#vm-more'); m.hidden = !m.hidden; return; }
      case 'clone': {
        $('#vm-more').hidden = true;
        const r = await formModal({
          title: `Clone ${vm.name}`, okLabel: 'Clone',
          intro: 'Creates a full copy with new disks, new MAC addresses and a new UUID. The VM must be stopped. Passthrough devices are not copied.',
          fields: [{ name: 'name', label: 'Name of the new VM', value: vm.name + '-clone', full: true }],
          onSubmit: v => POST(`/api/vms/${uuid}/clone`, v),
        });
        if (r) { toast('Cloning started – see Tasks for progress', 'ok'); watchTask(r.task, () => refreshVMs()); }
        return;
      }
      case 'delete': {
        $('#vm-more').hidden = true;
        const r = await formModal({
          title: `Delete ${vm.name}`, okLabel: 'Delete VM', danger: true,
          intro: html`This removes the VM ${vm.state !== 'stopped' ? html`<b>and stops it immediately</b>` : ''}. Type the VM name to confirm.`,
          fields: [{ name: 'confirm', label: 'VM name', value: '', full: true }, { name: 'disks', label: 'Also delete its disk images (cannot be undone)', type: 'checkbox', value: true, full: true }],
          onSubmit: v => {
            if (v.confirm !== vm.name) throw new Error('The name does not match');
            return DEL(`/api/vms/${uuid}?delete_disks=${v.disks ? 'true' : 'false'}`);
          },
        });
        if (r) { toast(`${vm.name} deleted`, 'ok'); await refreshVMs(); go('#/'); }
        return;
      }
    }
  }

  main.onclick = e => {
    const more = $('#vm-more');
    if (more && !e.target.closest('.menu')) more.hidden = true;
    const p = e.target.closest('[data-power]');
    if (p) return power(p.dataset.power);
    const r = e.target.closest('[data-range]');
    if (r) { range = r.dataset.range; loadCharts(); return; }
    const a = e.target.closest('[data-act]');
    if (a) { e.stopPropagation(); hwAction(a.dataset.act, a); }
  };

  header();
  await renderTab();
  every(5000, async () => {
    try {
      const prevState = vm.state;
      await reload();
      if (tab === 'summary') {
        const c = $('#vm-cards'); if (c) setHTML(c, summaryCards());
      }
      if (tab === 'console' && prevState !== vm.state) renderTab();
    } catch (e) { /* ignore poll errors */ }
  });
  every(30000, () => { if (tab === 'summary') loadCharts().catch(() => {}); });
}

async function usbAttachDialog(vm) {
  const devs = await GET('/api/host/usb');
  if (!devs.length) { toast('No USB devices found on the host', 'error'); return null; }
  return formModal({
    title: `Pass a USB device to ${vm.name}`, wide: true,
    intro: 'The device is detached from the host and handed to the VM (hot-plug works while the VM runs). Devices are matched by vendor:product ID, so the assignment survives re-plugging; if the device is unplugged, the VM still starts without it. Several identical devices can only be told apart by USB port number, which changes when they are re-plugged.',
    fields: [{
      name: 'dev', label: 'USB device', type: 'select', full: true, value: '',
      options: devs.map((d, i) => ({ value: i, label: `${d.manufacturer ? d.manufacturer + ' ' : ''}${d.name} [${d.id}] bus ${d.bus} dev ${d.device}${d.assigned_to.length ? ' – used by ' + d.assigned_to.join(', ') : ''}` })),
    }],
    onSubmit: v => {
      const d = devs[+v.dev];
      const body = { vendor: d.vendor, product: d.product };
      if (d.duplicate) { body.bus = d.bus; body.device = d.device; }
      return POST(`/api/vms/${vm.uuid}/usb`, body).then(r => { toast(`${d.name} attached`, 'ok'); return showNote(r); });
    },
  });
}

// PCI devices the host itself uses (management NIC, root disk controller, console
// GPU) need explicit consent; the server refuses them without force=true.
async function attachPci(vm, dev) {
  let force = false;
  if (dev.host_use && dev.host_use.length) {
    force = await confirmDialog('This device is used by the host', html`<div class="stack">
      <div><b class="mono">${dev.address}</b> ${dev.name}:</div>
      <ul>${dev.host_use.map(r => html`<li>${r}</li>`)}</ul>
      <div>When <b>${vm.name}</b> starts, the host loses this device. If it carries your connection to the server or its system disk, <b>the server becomes unreachable</b> until the VM is stopped from the local console.</div></div>`,
    { okLabel: 'Pass it through anyway', danger: true });
    if (!force) return null;
  }
  return run(() => POST(`/api/vms/${vm.uuid}/pci`, { address: dev.address, force }), `${dev.address} attached to ${vm.name}`);
}

const NIC_MODELS = [{ value: 'virtio', label: 'VirtIO (best performance, Linux / Windows with drivers)' }, { value: 'e1000e', label: 'Intel e1000e (works without drivers)' }, { value: 'e1000', label: 'Intel e1000' }, { value: 'rtl8139', label: 'Realtek RTL8139' }];
const BUS_OPTIONS = [{ value: 'virtio', label: 'VirtIO block (fastest)' }, { value: 'scsi', label: 'VirtIO SCSI (supports TRIM)' }, { value: 'sata', label: 'SATA (works without drivers)' }];

async function networkOptions(node = S.node) {
  const n = await GET('/api/networks', node);
  const kind = { nat: 'NAT', routed: 'routed', route: 'routed', open: 'routed', isolated: 'isolated' };
  return [...n.networks.map(x => ({ value: 'network:' + x.name, label: (x.vpn ? `VPN "${x.vpn}" – internet only through WireGuard (${x.name})` : `${x.name} – virtual network (${kind[x.forward] || x.forward})`) + (x.active ? '' : ', stopped') })),
    ...n.bridges.map(b => ({ value: 'bridge:' + b, label: `Host bridge ${b} – gets an address from your LAN` }))];
}

async function pciAttachDialog(vm) {
  const p = await GET('/api/host/pci');
  if (!p.iommu) {
    await modal({ title: 'IOMMU not enabled', body: html`<div>PCI passthrough needs IOMMU. Add <code>intel_iommu=on iommu=pt</code> (Intel) or <code>amd_iommu=on iommu=pt</code> (AMD) to <code>GRUB_CMDLINE_LINUX_DEFAULT</code> in <code>/etc/default/grub</code>, run <code>sudo update-grub</code> and reboot. VT-d / AMD-Vi must also be enabled in the BIOS.</div>` });
    return null;
  }
  const address = await formModal({
    title: `Pass a PCI device to ${vm.name}`, wide: true, okLabel: 'Attach',
    intro: 'All devices in the same IOMMU group must be passed through together. The device is unbound from its host driver while the VM runs. GPUs usually also need their audio function. Devices marked ⚠ are used by the host.',
    fields: [{ name: 'address', label: 'PCI device', type: 'select', full: true, value: '', options: p.devices.map(d => ({ value: d.address, label: `${d.host_use && d.host_use.length ? '⚠ ' : ''}${d.address} ${d.class}: ${d.name} (group ${d.iommu_group ?? '?'}, driver ${d.driver || 'none'})${d.assigned_to.length ? ' – used by ' + d.assigned_to.join(', ') : ''}` })) }],
    onSubmit: v => v.address,
  });
  if (!address) return null;
  return attachPci(vm, p.devices.find(d => d.address === address));
}

function watchTask(id, onDone, node = S.node) {
  const t = setInterval(async () => {
    try {
      const list = await GET('/api/tasks', node);
      const task = list.find(x => x.id === id);
      if (!task || task.status === 'running') return;
      clearInterval(t);
      toast(`${task.description}: ${task.message}`, task.status === 'ok' ? 'ok' : 'error', 8000);
      if (onDone) onDone(task);
    } catch (e) { clearInterval(t); }
  }, 2000);
}

// =====================================================================
// Storage
// =====================================================================
async function viewStorage(main, alive) {
  async function load() {
    const [pools, fss] = await Promise.all([GET('/api/storage/pools'), GET('/api/storage/filesystems')]);
    if (!alive()) return;
    setHTML(main, html`
      <div class="page-head"><h1>Storage</h1><div class="actions"><button class="primary" data-act="add-pool">${icon('plus')} Add directory pool</button></div></div>
      <div class="stack">
        <div class="card"><div class="card-head"><h3>Storage pools</h3></div><div class="card-body flush table-wrap">
          <table class="tbl"><thead><tr><th>Name</th><th>Path</th><th>Status</th><th>Usage</th><th class="right">Volumes</th><th></th></tr></thead><tbody>
          ${pools.map(p => html`<tr class="clickable" data-pool="${p.name}">
            <td><b>${p.name}</b>${p.protected ? html` <span class="muted small">(built-in)</span>` : ''}</td>
            <td class="mono small">${p.path}</td>
            <td>${p.active ? html`<span class="badge ok">active</span>` : html`<span class="badge">inactive</span>`}${p.autostart ? '' : html` <span class="muted small">no autostart</span>`}</td>
            <td style="min-width:200px">${p.active ? usageBar(p.allocation, p.capacity) : '–'}</td>
            <td class="right">${p.volumes}</td>
            <td class="actions">${p.protected ? '' : html`<button class="sm danger" data-act="del-pool" data-name="${p.name}">Remove</button>`}</td></tr>`)}
          </tbody></table></div></div>
        <div class="card"><div class="card-head"><h3>Host filesystems</h3></div><div class="card-body flush table-wrap">
          <table class="tbl"><thead><tr><th>Mount point</th><th>Device</th><th>Type</th><th>Usage</th></tr></thead><tbody>
          ${fss.map(f => html`<tr><td class="mono">${f.mount}</td><td class="mono small">${f.device}</td><td>${f.fstype}</td><td style="min-width:220px">${usageBar(f.used, f.total)}</td></tr>`)}
          </tbody></table></div></div>
        <div class="notice info small">To use another disk: format and mount it (e.g. at <code>/mnt/data</code>, add it to <code>/etc/fstab</code>), then add a directory pool pointing to a folder on it. New VM disks can then be placed there.</div>
      </div>`);
  }
  main.onclick = async e => {
    const a = e.target.closest('[data-act]');
    if (a && a.dataset.act === 'add-pool') {
      const r = await formModal({
        title: 'Add directory storage pool', fields: [
          { name: 'name', label: 'Name', value: '', placeholder: 'data', full: true },
          { name: 'path', label: 'Directory (absolute path)', value: '', placeholder: '/mnt/data/vms', full: true, hint: 'Created if it does not exist' }],
        onSubmit: v => POST('/api/storage/pools', v),
      });
      if (r) { toast('Pool added', 'ok'); load(); }
      return;
    }
    if (a && a.dataset.act === 'del-pool') {
      e.stopPropagation();
      if (await confirmDialog('Remove pool', html`Stop managing pool <b>${a.dataset.name}</b>? Files on disk are <b>not</b> deleted.`, { okLabel: 'Remove', danger: true })) {
        if (await run(() => DEL(`/api/storage/pools/${encodeURIComponent(a.dataset.name)}`), 'Pool removed')) load();
      }
      return;
    }
    const tr = e.target.closest('[data-pool]');
    if (tr) go('#/storage/' + encodeURIComponent(tr.dataset.pool));
  };
  await load();
}

async function viewPool(main, alive, name) {
  async function load() {
    const [pools, vols] = await Promise.all([GET('/api/storage/pools'), GET(`/api/storage/pools/${encodeURIComponent(name)}/volumes`)]);
    if (!alive()) return;
    const p = pools.find(x => x.name === name);
    if (!p) throw new Error('Pool not found');
    setHTML(main, html`
      <div class="page-head"><h1><a href="${link('#/storage')}">Storage</a> / ${name}</h1><div class="actions"><button class="primary" data-act="add-vol">${icon('plus')} Create volume</button></div></div>
      <div class="stack">
        <div class="card"><div class="card-body row" style="gap:24px">
          <div><div class="muted small">Path</div><div class="mono">${p.path}</div></div>
          <div class="grow" style="max-width:420px">${usageBar(p.allocation, p.capacity)}</div>
          <div><div class="muted small">Free</div><b>${fmtBytes(p.available)}</b></div></div></div>
        <div class="card"><div class="card-head"><h3>Volumes</h3></div><div class="card-body flush table-wrap">
          ${vols.length ? html`<table class="tbl"><thead><tr><th>Name</th><th>Format</th><th class="right">Size</th><th class="right">On disk</th><th>Used by</th><th></th></tr></thead><tbody>
          ${vols.map(v => html`<tr><td class="mono">${v.name}</td><td>${v.format}</td><td class="right nowrap">${fmtBytes(v.capacity)}</td><td class="right nowrap">${fmtBytes(v.allocation)}</td>
            <td>${v.used_by.length ? v.used_by.join(', ') : html`<span class="muted">–</span>`}</td>
            <td class="actions">${v.used_by.length ? '' : html`<button class="sm" data-act="resize" data-vol="${v.name}" data-cap="${v.capacity}">Resize</button> <button class="sm danger" data-act="del" data-vol="${v.name}">Delete</button>`}</td></tr>`)}
          </tbody></table>` : html`<div class="empty">No volumes in this pool</div>`}</div></div>
      </div>`);
  }
  main.onclick = async e => {
    const a = e.target.closest('[data-act]');
    if (!a) return;
    const base = `/api/storage/pools/${encodeURIComponent(name)}/volumes`;
    if (a.dataset.act === 'add-vol') {
      const r = await formModal({
        title: 'Create volume', fields: [
          { name: 'name', label: 'Name', value: '', placeholder: 'data-disk', full: true },
          { name: 'size_gb', label: 'Size (GiB)', type: 'number', value: 32, min: 1 },
          { name: 'format', label: 'Format', type: 'select', value: 'qcow2', options: [{ value: 'qcow2', label: 'qcow2 (thin, snapshots)' }, { value: 'raw', label: 'raw (fastest)' }] }],
        onSubmit: v => POST(base, v),
      });
      if (r) { toast('Volume created', 'ok'); showNote(r); load(); }
    } else if (a.dataset.act === 'del') {
      if (await confirmDialog('Delete volume', html`Permanently delete <b class="mono">${a.dataset.vol}</b>?`, { okLabel: 'Delete', danger: true })) {
        if (await run(() => DEL(`${base}/${encodeURIComponent(a.dataset.vol)}`), 'Volume deleted')) load();
      }
    } else if (a.dataset.act === 'resize') {
      const cur = +a.dataset.cap / 1073741824;
      const r = await formModal({
        title: `Resize ${a.dataset.vol}`, fields: [{ name: 'size_gb', label: 'New size (GiB)', type: 'number', value: Math.ceil(cur) + 10, min: Math.ceil(cur), hint: `Current ${cur.toFixed(1)} GiB` }],
        onSubmit: v => POST(`${base}/${encodeURIComponent(a.dataset.vol)}/resize`, v),
      });
      if (r) { toast('Volume resized', 'ok'); load(); }
    }
  };
  await load();
}

// =====================================================================
// ISO images
// =====================================================================
function uploadIso(file, entry) {
  return new Promise((resolve, reject) => {
    const x = new XMLHttpRequest();
    entry.xhr = x;
    x.open('PUT', viaNode('/api/isos/upload?name=' + encodeURIComponent(file.name), entry.node));
    x.setRequestHeader('X-MyVirt', '1');
    x.setRequestHeader('Content-Type', 'application/octet-stream');
    x.upload.onprogress = e => { if (e.lengthComputable) { entry.progress = e.loaded / e.total * 100; entry.loaded = e.loaded; } };
    x.onload = () => {
      if (x.status >= 200 && x.status < 300) resolve();
      else { let m = x.statusText; try { m = JSON.parse(x.responseText).detail; } catch (e) { /* ignore */ } reject(new Error(m)); }
    };
    x.onerror = () => reject(new Error('Upload failed (network error)'));
    x.onabort = () => reject(new Error('Upload cancelled'));
    x.send(file);
  });
}
async function startUploads(files, onChange, node = S.node) {
  for (const file of files) {
    const entry = { name: file.name, size: file.size, progress: 0, loaded: 0, status: 'uploading', error: '', node };
    uploads.unshift(entry);
    onChange();
    try { await uploadIso(file, entry); entry.status = 'done'; entry.progress = 100; toast(`${file.name} uploaded`, 'ok'); }
    catch (e) { entry.status = 'error'; entry.error = e.message; toast(`${file.name}: ${e.message}`, 'error', 8000); }
    onChange(true);
  }
}

async function viewIsos(main, alive) {
  setHTML(main, html`
    <div class="page-head"><h1>ISO images</h1><div class="actions">
      <button data-act="download">${icon('download')} Download from URL</button>
      <button class="primary" data-act="pick">${icon('upload')} Upload</button>
      <input type="file" id="iso-file" accept=".iso,.img" multiple hidden></div></div>
    <div class="stack">
      <div class="dropzone" id="iso-drop">Drop .iso files here to upload them to the ISO library</div>
      <div id="iso-uploads"></div>
      <div class="card"><div class="card-body flush table-wrap" id="iso-list"></div></div>
    </div>`);
  const renderUploads = () => {
    const el = $('#iso-uploads');
    if (!el) return;
    const active = uploads.filter(u => u.status !== 'done');
    setHTML(el, active.length ? html`<div class="card"><div class="card-head"><h3>Uploads</h3></div><div class="card-body flush"><table class="tbl"><tbody>
      ${active.map((u, i) => html`<tr><td class="mono">${u.name}</td><td style="width:40%">${u.status === 'error' ? html`<span class="badge bad">${u.error}</span>` : html`<div class="progress"><span style="width:${u.progress.toFixed(1)}%"></span></div>`}</td>
        <td class="right nowrap small">${fmtBytes(u.loaded)} / ${fmtBytes(u.size)}</td>
        <td class="actions">${u.status === 'uploading' ? html`<button class="sm" data-cancel="${i}">Cancel</button>` : html`<button class="sm" data-clear="${i}">Dismiss</button>`}</td></tr>`)}
      </tbody></table></div></div>` : '');
  };
  async function load() {
    const list = await GET('/api/isos');
    if (!alive()) return;
    setHTML($('#iso-list'), list.length ? html`<table class="tbl"><thead><tr><th>Name</th><th class="right">Size</th><th>Uploaded</th><th>Inserted in</th><th></th></tr></thead><tbody>
      ${list.map(i => html`<tr><td class="mono">${i.name}</td><td class="right nowrap">${fmtBytes(i.size)}</td><td class="nowrap">${fmtTime(i.modified)}</td>
        <td>${i.used_by.length ? i.used_by.join(', ') : html`<span class="muted">–</span>`}</td>
        <td class="actions"><button class="sm danger" data-del="${i.name}" ${raw(i.used_by.length ? 'disabled title="Eject it from the VMs first"' : '')}>Delete</button></td></tr>`)}
      </tbody></table>` : html`<div class="empty">No ISO images yet. Upload one or download it directly from a URL (e.g. the Ubuntu or Debian download page).</div>`);
  }
  const onChange = finished => { renderUploads(); if (finished) load().catch(() => {}); };
  const fileInput = $('#iso-file');
  fileInput.onchange = () => { startUploads(Array.from(fileInput.files), onChange); fileInput.value = ''; };
  const drop = $('#iso-drop');
  drop.ondragover = e => { e.preventDefault(); drop.classList.add('over'); };
  drop.ondragleave = () => drop.classList.remove('over');
  drop.ondrop = e => { e.preventDefault(); drop.classList.remove('over'); startUploads(Array.from(e.dataTransfer.files), onChange); };
  main.onclick = async e => {
    const a = e.target.closest('[data-act]');
    if (a && a.dataset.act === 'pick') return fileInput.click();
    if (a && a.dataset.act === 'download') {
      const r = await formModal({
        title: 'Download ISO from URL', wide: true, okLabel: 'Download',
        intro: 'The server downloads the file directly – useful for large images. Progress is shown under Tasks.',
        fields: [
          { name: 'url', label: 'URL', value: '', placeholder: 'https://releases.ubuntu.com/24.04/ubuntu-24.04.1-live-server-amd64.iso', full: true },
          { name: 'name', label: 'Save as (optional)', value: '', placeholder: 'derived from the URL', full: true, hint: 'Windows VirtIO drivers: https://fedorapeople.org/groups/virt/virtio-win/direct-downloads/stable-virtio/virtio-win.iso' }],
        onSubmit: v => POST('/api/isos/download', { url: v.url, name: v.name || null }),
      });
      if (r) { toast('Download started', 'ok'); watchTask(r.task, () => load().catch(() => {})); }
      return;
    }
    const d = e.target.closest('[data-del]');
    if (d && await confirmDialog('Delete ISO', html`Delete <b class="mono">${d.dataset.del}</b>?`, { okLabel: 'Delete', danger: true })) {
      if (await run(() => DEL('/api/isos/' + encodeURIComponent(d.dataset.del)), 'ISO deleted')) load();
    }
    const c = e.target.closest('[data-cancel]');
    if (c) { const u = uploads.filter(x => x.status !== 'done')[+c.dataset.cancel]; if (u && u.xhr) u.xhr.abort(); }
    const cl = e.target.closest('[data-clear]');
    if (cl) { const u = uploads.filter(x => x.status !== 'done')[+cl.dataset.clear]; if (u) u.status = 'done'; renderUploads(); }
  };
  renderUploads();
  await load();
  every(1000, renderUploads);
}

// =====================================================================
// Host devices
// =====================================================================
async function viewDevices(main, alive) {
  async function load() {
    const [usb, pci, disks] = await Promise.all([GET('/api/host/usb'), GET('/api/host/pci'), GET('/api/host/disks')]);
    if (!alive()) return;
    setHTML(main, html`
      <div class="page-head"><h1>Host devices</h1><div class="actions"><button data-act="reload">${icon('refresh')} Refresh</button></div></div>
      <div class="stack">
        <div class="card"><div class="card-head"><h3>USB devices</h3></div><div class="card-body flush table-wrap">
          ${usb.length ? html`<table class="tbl"><thead><tr><th>Device</th><th>ID</th><th>Bus / Dev</th><th>Speed</th><th>Assigned to</th><th></th></tr></thead><tbody>
          ${usb.map((d, i) => html`<tr><td><b>${d.name}</b><div class="muted small">${d.manufacturer}${d.serial ? ' · S/N ' + d.serial : ''}</div></td><td class="mono">${d.id}</td>
            <td class="nowrap">${d.bus} / ${d.device}</td><td class="nowrap">${d.speed ? d.speed + ' Mbit/s' : ''}</td>
            <td>${d.assigned_to.length ? d.assigned_to.map(n => html`<span class="badge ok">${n}</span> `) : html`<span class="muted">host</span>`}</td>
            <td class="actions"><button class="sm" data-usb="${i}">Pass to VM…</button></td></tr>`)}
          </tbody></table>` : html`<div class="empty">No USB devices detected</div>`}</div></div>
        <div class="card"><div class="card-head"><h3>Disks and SSDs</h3></div><div class="card-body flush table-wrap">
          ${disks.length ? html`<table class="tbl"><thead><tr><th>Disk</th><th>Connection</th><th>Size</th><th>Contains</th><th>Used by</th><th></th></tr></thead><tbody>
          ${disks.map(d => html`<tr><td><b>${d.model || 'Disk'}</b><div class="muted small">${d.name}${d.serial ? ' · S/N ' + d.serial : ''}</div></td><td class="nowrap">${(d.tran || '–').toUpperCase()}${d.ssd ? ' SSD' : ''}</td>
            <td class="nowrap">${fmtBytes(d.size)}</td><td class="small">${diskContent(d) || html`<span class="muted">empty</span>`}</td>
            <td class="small">${d.assigned_to.length ? d.assigned_to.map(n => html`<span class="badge ok">${n}</span> `) : ''}${d.blocked.length ? d.blocked.join('; ') : d.assigned_to.length ? '' : html`<span class="muted">nobody</span>`}</td>
            <td class="actions"><button class="sm" data-disk="${d.id}" ${raw(d.blocked.length ? 'disabled' : '')}>Pass to VM…</button></td></tr>`)}
          </tbody></table>` : html`<div class="empty">No disks detected</div>`}</div></div>
        <div class="card"><div class="card-head"><h3>PCI devices</h3>${pci.iommu ? html`<span class="badge ok">IOMMU enabled</span>` : html`<span class="badge warn">IOMMU disabled</span>`}</div>
          ${pci.iommu ? '' : html`<div class="card-body"><div class="notice warn small">PCI passthrough requires IOMMU: enable VT-d / AMD-Vi in the BIOS and add <code>intel_iommu=on iommu=pt</code> or <code>amd_iommu=on iommu=pt</code> to <code>GRUB_CMDLINE_LINUX_DEFAULT</code> in <code>/etc/default/grub</code>, then <code>sudo update-grub</code> and reboot.</div></div>`}
          <div class="card-body flush table-wrap"><table class="tbl"><thead><tr><th>Address</th><th>Class</th><th>Device</th><th>IOMMU group</th><th>Driver</th><th>Assigned to</th><th></th></tr></thead><tbody>
          ${pci.devices.map(d => html`<tr><td class="mono">${d.address}</td><td class="nowrap">${d.class}</td><td>${d.name}${d.host_use && d.host_use.length ? html`<div><span class="badge warn" title="${d.host_use.join('; ')}">used by the host</span></div>` : ''}</td><td>${d.iommu_group ?? '–'}</td><td class="mono small">${d.driver || '–'}</td>
            <td>${d.assigned_to.length ? d.assigned_to.map(n => html`<span class="badge ok">${n}</span> `) : html`<span class="muted">host</span>`}</td>
            <td class="actions">${pci.iommu ? html`<button class="sm" data-pci="${d.address}">Pass to VM…</button>` : ''}</td></tr>`)}
          </tbody></table></div></div>
      </div>`);
    main._usb = usb;
    main._pci = pci.devices;
  }
  async function pickVM(title) {
    const vms = S.vms.filter(v => v.type !== 'ct');
    if (!vms.length) { toast('Create a VM first', 'error'); return null; }
    const r = await formModal({ title, fields: [{ name: 'vm', label: 'Virtual machine', type: 'select', value: vms[0].uuid, full: true, options: vms.map(v => ({ value: v.uuid, label: `${v.name} (${STATE_LABEL[v.state]})` })) }], okLabel: 'Next', onSubmit: v => v.vm });
    return r ? S.vms.find(v => v.uuid === r) : null;
  }
  main.onclick = async e => {
    if (e.target.closest('[data-act=reload]')) return load();
    const u = e.target.closest('[data-usb]');
    if (u) {
      const d = main._usb[+u.dataset.usb];
      const vm = await pickVM(`Pass ${d.name} to…`);
      if (!vm) return;
      const body = { vendor: d.vendor, product: d.product };
      if (d.duplicate) { body.bus = d.bus; body.device = d.device; }
      if (await run(() => POST(`/api/vms/${vm.uuid}/usb`, body), `${d.name} attached to ${vm.name}`)) load();
      return;
    }
    const k = e.target.closest('[data-disk]');
    if (k) {
      const vm = await pickVM('Pass the disk to…');
      if (vm && await physicalDiskDialog(vm, k.dataset.disk)) load();
      return;
    }
    const p = e.target.closest('[data-pci]');
    if (p) {
      const vm = await pickVM(`Pass ${p.dataset.pci} to…`);
      const dev = (main._pci || []).find(d => d.address === p.dataset.pci);
      if (vm && dev && await attachPci(vm, dev)) load();
    }
  };
  await load();
}

// =====================================================================
// Tasks
// =====================================================================
async function viewTasks(main, alive) {
  setHTML(main, html`<div class="page-head"><h1>Tasks</h1></div><div class="card"><div class="card-body flush table-wrap" id="task-list"></div></div>`);
  async function load() {
    const list = await GET('/api/tasks');
    if (!alive()) return;
    setHTML($('#task-list'), list.length ? html`<table class="tbl"><thead><tr><th>Started</th><th>Task</th><th>Status</th><th>Progress</th><th>Message</th><th></th></tr></thead><tbody>
      ${list.map(t => html`<tr><td class="nowrap">${fmtTime(t.started)}</td><td>${t.description}</td>
        <td><span class="badge ${t.status === 'ok' ? 'ok' : t.status === 'error' ? 'bad' : 'warn'}">${t.status}</span></td>
        <td style="min-width:140px"><div class="progress"><span style="width:${t.progress.toFixed(1)}%"></span></div></td>
        <td class="small">${t.message}</td>
        <td class="actions">${t.status === 'running' ? html`<button class="sm" data-cancel="${t.id}">Cancel</button>` : ''}</td></tr>`)}
      </tbody></table>` : html`<div class="empty">No background tasks since the service started</div>`);
  }
  main.onclick = async e => { const c = e.target.closest('[data-cancel]'); if (c) { await run(() => POST(`/api/tasks/${c.dataset.cancel}/cancel`)); load(); } };
  await load();
  every(2000, () => load().catch(() => {}));
}

// =====================================================================
// Settings
// =====================================================================
// Updates from GitHub: only when somebody clicks, never automatically
async function updateCard(box, alive) {
  let u = await GET('/api/update', ''), checking = false, lost = 0;
  if (!alive()) return;
  const draw = () => {
    const f = u.found, l = u.last || {}, running = l.state === 'running';
    setHTML(box, html`<div>Installed version: <b>${u.installed}</b>${l.state === 'ok' && l.version === u.installed ? html` <span class="muted small">since ${fmtTime(l.finished)}</span>` : ''}</div>
      ${running ? html`<div><b>Installing version ${l.version}</b><div class="small">${lost > 2 ? 'MyVirt is restarting…' : l.step ? `Step ${l.step} of ${l.total}: ${l.message}` : l.message + '…'}</div></div>
        <div class="progress"><span style="width:${l.total ? Math.round((l.step - 1) / l.total * 100) : 2}%"></span></div>
        ${lost > 100 ? html`<div class="notice warn small">The server has not answered for some minutes. On the server, see: <code>systemctl status myvirt</code> and <code>journalctl -u myvirt-update</code></div>`
          : html`<div class="muted small">This takes a few minutes. Your machines keep running. This page reloads by itself at the end.</div>`}` : html`
        ${l.state === 'error' ? html`<div class="notice bad small"><b>The update to ${l.version} failed.</b> ${l.message}
          ${l.log ? html`<details><summary>Details</summary><pre class="mono small" style="white-space:pre-wrap;max-height:260px;overflow:auto">${l.log}</pre></details>` : ''}</div>` : ''}
        ${f && f.newer ? html`<div class="notice"><b>Version ${f.version} is available</b> (${new Date(f.date).toLocaleDateString()})<div class="small">${f.message}</div></div>`
          : f ? html`<div>MyVirt is up to date. <span class="muted small">Checked ${fmtTime(f.checked)}</span></div>` : ''}
        <div class="row"><button class="${f && f.newer ? '' : 'primary'}" data-upd="check" ${raw(checking ? 'disabled' : '')}>${checking ? 'Checking…' : 'Check for updates'}</button>
          ${f && f.newer ? html`<button class="primary" data-upd="install" ${raw(checking ? 'disabled' : '')}>Install version ${f.version}</button>` : ''}</div>`}
      <div class="muted small">MyVirt never looks for updates or installs them by itself. Source: <a href="${u.page}/commits/main" target="_blank" rel="noopener noreferrer">${u.page.replace('https://', '')}</a></div>`);
  };
  box.onclick = async e => {
    const b = e.target.closest('[data-upd]');
    if (!b || checking) return;
    const f = u.found;
    if (b.dataset.upd === 'install' && !(await confirmDialog(`Install version ${f.version}?`, html`MyVirt ${u.installed} is replaced by ${f.version}. Machines, users and settings are kept, and running machines keep running.
      The web page is away for a moment at the end. If the update fails, MyVirt goes back to ${u.installed}.`, { okLabel: 'Install' }))) return;
    checking = true; draw();
    const r = await run(() => (b.dataset.upd === 'check' ? POST('/api/update/check', {}, '') : POST('/api/update/install', { commit: f.commit }, '')));
    checking = false;
    if (r && b.dataset.upd === 'check') u = r;
    else if (r) u = await GET('/api/update', '').catch(() => ({ ...u, last: { state: 'running', version: f.version, message: 'Starting' } }));
    if (alive()) draw();
  };
  every(3000, async () => {
    if (!u.last || u.last.state !== 'running') return;
    try { u = await GET('/api/update', ''); lost = 0; } catch (e) { lost++; }
    if (!alive()) return;
    if (u.last && u.last.state === 'ok') { location.reload(); return; }  // the new version brings new page files
    draw();
  });
  draw();
}

async function viewSettings(main, alive) {
  setHTML(main, html`<div class="page-head"><h1>Settings</h1></div>
    <div class="grid cols-2">
      <div class="card"><div class="card-head"><h3>Change password</h3></div><div class="card-body">
        <form id="pw-form" class="stack">
          <label class="field"><span>Current password</span><input type="password" name="old" autocomplete="current-password" required></label>
          <label class="field"><span>New password (min. 8 characters)</span><input type="password" name="new1" autocomplete="new-password" minlength="8" required></label>
          <label class="field"><span>Repeat new password</span><input type="password" name="new2" autocomplete="new-password" required></label>
          <div><button class="primary" type="submit">Change password</button></div>
        </form></div></div>
      <div class="card"><div class="card-head"><h3>Updates</h3></div><div class="card-body stack" id="updates"><div class="muted">Loading…</div></div></div>
      <div class="card"><div class="card-head"><h3>About</h3></div><div class="card-body stack">
        <div>Logged in as <b>${S.user}</b>.</div>
        <div class="small muted">MyVirt manages KVM/QEMU virtual machines through libvirt and LXC containers through Incus. Service: <code>systemctl status myvirt</code>, logs: <code>journalctl -u myvirt -f</code>.
        Users can be managed on the server with <code>sudo myvirt-admin</code>.</div>
      </div></div>
    </div>`);
  $('#pw-form').onsubmit = async e => {
    e.preventDefault();
    const f = e.target;
    if (f.new1.value !== f.new2.value) return toast('New passwords do not match', 'error');
    const r = await run(() => POST('/api/auth/password', { old_password: f.old.value, new_password: f.new1.value }), 'Password changed – please log in again');
    if (r) showLogin();
  };
  updateCard($('#updates'), alive).catch(e => { if (alive()) setHTML($('#updates'), html`<div class="notice bad">${e.message}</div>`); });
}
