/*!
 * amit/cdn UI behaviour — loaded once per full page load (head, deferred) on every page.
 *
 * Design rules that keep this safe with Turbo and the instant-folder renderer:
 *   - Everything is DELEGATED from `document`. Turbo swaps <body> on every visit, and cached snapshots lose
 *     element-level listeners, so nothing is bound to individual elements.
 *   - Page set-up lives in init(), which is idempotent and runs on DOMContentLoaded and every turbo:load.
 *   - Page markup is built with textContent / escaped strings, never by concatenating raw names into HTML.
 *
 * Sections: helpers · header/menus · copy · listing (filter, sort, zip, truncation) · upload ·
 *           history · search · file preview · lifecycle
 */
(function () {
  'use strict';
  if (window.__cdnApp) return;
  window.__cdnApp = true;

  // ---------------------------------------------------------------------------------------------
  // helpers
  // ---------------------------------------------------------------------------------------------
  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));
  const ESC = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
  const esc = (v) => String(v == null ? '' : v).replace(/[&<>"']/g, (c) => ESC[c]);
  const store = {
    get(key, fallback) { try { const v = localStorage.getItem(key); return v == null ? fallback : v; } catch (e) { return fallback; } },
    set(key, value) { try { localStorage.setItem(key, value); } catch (e) { /* private mode */ } },
    del(key) { try { localStorage.removeItem(key); } catch (e) { /* ignore */ } },
    json(key) { try { const v = JSON.parse(localStorage.getItem(key) || '[]'); return Array.isArray(v) ? v : []; } catch (e) { return []; } },
  };

  function formatBytes(n) {
    if (!n || n < 0) return '0 B';
    if (n < 1024) return n + ' B';
    if (n < 1048576) return (n / 1024).toFixed(1) + ' KB';
    if (n < 1073741824) return (n / 1048576).toFixed(1) + ' MB';
    return (n / 1073741824).toFixed(2) + ' GB';
  }

  const ICON = {
    check: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12"/></svg>',
    alert: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>',
    file: '<svg class="file-icon-list" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M14.5 2H4v20h16V7.5z"/><polyline points="14 2 14 8 20 8"/></svg>',
    folder: '<svg class="folder-icon" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M22 21H2V3h7l2 3h11z"/></svg>',
    copy: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>',
    download: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 15V3"/><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="m7 10 5 5 5-5"/></svg>',
    upload: '<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/></svg>',
    grid: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/></svg>',
    list: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><circle cx="3.5" cy="6" r="0.5"/><circle cx="3.5" cy="12" r="0.5"/><circle cx="3.5" cy="18" r="0.5"/></svg>',
  };

  function toast(message, opts) {
    const o = opts || {};
    const region = $('#toasts');
    if (!region) return;
    const el = document.createElement('div');
    el.className = 'toast' + (o.type ? ' toast--' + o.type : '');
    el.innerHTML = (o.type === 'error' ? ICON.alert : ICON.check) + '<span></span>';
    el.lastChild.textContent = message;
    region.appendChild(el);
    while (region.children.length > 3) region.removeChild(region.firstChild);
    setTimeout(() => {
      el.classList.add('is-leaving');
      setTimeout(() => el.remove(), 200);
    }, o.ms || 2200);
  }

  async function copyText(text) {
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
        return true;
      }
    } catch (e) { /* fall through to the legacy path */ }
    try {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.setAttribute('readonly', '');
      ta.style.cssText = 'position:fixed;top:0;left:0;opacity:0';
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand('copy');
      ta.remove();
      return ok;
    } catch (e) { return false; }
  }

  function flashButton(btn, label) {
    if (!btn) return;
    const span = btn.querySelector('span');
    const prev = span ? span.textContent : null;
    btn.classList.add('is-done');
    if (span && label) span.textContent = label;
    clearTimeout(btn._flash);
    btn._flash = setTimeout(() => {
      btn.classList.remove('is-done');
      if (span && prev != null) span.textContent = prev;
    }, 1400);
  }

  function openDialog(id) {
    const d = document.getElementById(id);
    if (!d) return null;
    if (typeof d.showModal === 'function') { if (!d.open) d.showModal(); } else d.setAttribute('open', '');
    return d;
  }
  function closeDialog(d) {
    if (!d) return;
    if (typeof d.close === 'function') d.close(); else d.removeAttribute('open');
  }

  window.CDN = { toast, copyText, formatBytes, esc };

  // ---------------------------------------------------------------------------------------------
  // header, menus, copy, dialogs: one delegated click handler
  // ---------------------------------------------------------------------------------------------
  function closeMenus(except) {
    $$('.more.is-open').forEach((m) => {
      if (m === except) return;
      m.classList.remove('is-open');
      const b = $('.more__toggle', m); if (b) b.setAttribute('aria-expanded', 'false');
    });
    $$('.breadcrumb-menu.open').forEach((m) => {
      if (except && except.contains(m)) return;
      m.classList.remove('open');
      const b = m.parentElement && $('.breadcrumb-ellipsis', m.parentElement); if (b) b.setAttribute('aria-expanded', 'false');
    });
  }

  document.addEventListener('click', async (e) => {
    const t = e.target;
    if (!(t instanceof Element)) return;

    const act = t.closest('[data-action]');
    const action = act && act.getAttribute('data-action');

    if (action === 'more-toggle') {
      const more = act.closest('.more');
      const open = !more.classList.contains('is-open');
      closeMenus(open ? more : null);
      more.classList.toggle('is-open', open);
      act.setAttribute('aria-expanded', String(open));
      return;
    }
    if (action === 'crumb-menu') {
      const wrap = act.closest('.breadcrumb-collapsed');
      const menu = wrap && $('.breadcrumb-menu', wrap);
      if (!menu) return;
      const open = !menu.classList.contains('open');
      closeMenus(open ? wrap : null);
      menu.classList.toggle('open', open);
      act.setAttribute('aria-expanded', String(open));
      return;
    }
    if (action === 'copy-path') {
      const holder = act.closest('.breadcrumb-container');
      const base = (holder && holder.getAttribute('data-cdn-base')) || location.origin;
      const ok = await copyText(base.replace(/\/$/, '') + location.pathname);
      toast(ok ? 'Link copied' : 'Could not copy', ok ? {} : { type: 'error' });
      return;
    }
    if (action === 'dialog-close') {
      closeDialog(act.closest('dialog'));
      // an <a data-action="dialog-close"> still follows its href (the zip download)
      return;
    }
    if (action === 'view-toggle') {
      const next = document.documentElement.getAttribute('data-view') === 'grid' ? 'list' : 'grid';
      store.set(VIEW_KEY, next);
      setView(next);
      addThumbs();
      return;
    }
    if (action === 'clear-history') {
      store.del(act.getAttribute('data-key'));
      renderHistory();
      toast('History cleared');
      return;
    }

    // copy buttons: data-copy="text", data-copy-url="page"
    const copyBtn = t.closest('[data-copy], [data-copy-url]');
    if (copyBtn) {
      const text = copyBtn.hasAttribute('data-copy') ? copyBtn.getAttribute('data-copy') : location.href;
      const ok = await copyText(text);
      if (ok) { flashButton(copyBtn, 'Copied'); toast('Copied to clipboard'); } else toast('Could not copy', { type: 'error' });
      return;
    }

    // click on a dialog's backdrop closes it
    if (t.tagName === 'DIALOG') { closeDialog(t); return; }

    // click elsewhere closes open menus
    if (!t.closest('.more') && !t.closest('.breadcrumb-collapsed')) closeMenus(null);

    // listing / batch
    if (t.closest('#filter-clear')) {
      const input = $('#filter-input');
      if (input) { input.value = ''; input.dispatchEvent(new Event('input', { bubbles: true })); input.focus(); }
      return;
    }
    if (t.closest('#search-clear')) { clearSearch(); return; }
    if (t.closest('#url-clear')) { clearShortener(); return; }
    if (t.closest('#shorten-btn')) { shorten(); return; }
    const zipBtn = t.closest('#download-zip-btn');
    if (zipBtn) { e.preventDefault(); onZip(zipBtn); return; }

    // upload
    const folderBtn = t.closest('#folder-picker [data-folder]');
    if (folderBtn) {
      $$('#folder-picker [data-folder]').forEach((b) => {
        const on = b === folderBtn;
        b.classList.toggle('is-active', on);
        b.setAttribute('aria-pressed', String(on));
      });
      return;
    }
    if (t.closest('#url-upload-btn')) { uploadFromUrl(); return; }

    // history tabs
    const tab = t.closest('[data-history-tab]');
    if (tab) { switchTab(Number(tab.getAttribute('data-history-tab')), false); return; }
  });

  document.addEventListener('focusin', (e) => {
    const t = e.target;
    if (t instanceof HTMLInputElement && t.hasAttribute('data-select-on-focus')) t.select();
  });

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      closeMenus(null);
      return;
    }
    // history tabs: arrow keys move between tabs
    const tabEl = e.target instanceof Element && e.target.closest('[role="tab"]');
    if (tabEl && (e.key === 'ArrowRight' || e.key === 'ArrowLeft' || e.key === 'Home' || e.key === 'End')) {
      const tabs = $$('[role="tab"]', tabEl.parentElement);
      let i = tabs.indexOf(tabEl);
      if (e.key === 'ArrowRight') i = (i + 1) % tabs.length;
      else if (e.key === 'ArrowLeft') i = (i - 1 + tabs.length) % tabs.length;
      else if (e.key === 'Home') i = 0; else i = tabs.length - 1;
      e.preventDefault();
      switchTab(i, true);
      return;
    }
    // "/" focuses the page's main search/filter/url box
    if (e.key === '/' && !e.metaKey && !e.ctrlKey && !e.altKey) {
      const tag = (document.activeElement && document.activeElement.tagName) || '';
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
      const target = $('#filter-input') || $('#search-input') || $('#url-input');
      if (target) { e.preventDefault(); target.focus(); }
    }
  });

  // ---------------------------------------------------------------------------------------------
  // listing: filter, sort, zip, long-name truncation
  // ---------------------------------------------------------------------------------------------
  document.addEventListener('input', (e) => {
    const t = e.target;
    if (!(t instanceof HTMLInputElement)) return;
    if (t.id === 'filter-input') {
      const term = t.value.toLowerCase();
      const group = $('#filter-group');
      if (group) { if (t.value.length) group.setAttribute('data-has-text', 'true'); else group.removeAttribute('data-has-text'); }
      $$('#file-list .list-item[data-name]').forEach((item) => {
        const name = item.getAttribute('data-name').toLowerCase();
        if (name === '..') return;
        item.hidden = !name.includes(term);
      });
      scheduleTruncate();
    } else if (t.id === 'search-input') {
      onSearchInput(t);
    } else if (t.id === 'url-input') {
      const g = $('#shorten-group');
      if (g) { if (t.value.length) g.setAttribute('data-has-text', 'true'); else g.removeAttribute('data-has-text'); }
    }
  });

  document.addEventListener('change', (e) => {
    const t = e.target;
    if (t instanceof HTMLSelectElement && t.id === 'sort-select') {
      store.set('cdn_sort_v1', t.value);
      applySort();
    } else if (t instanceof HTMLInputElement && t.id === 'file-input') {
      if (t.files && t.files.length) handleFiles(t.files);
    }
  });

  const SIZE_UNITS = { B: 1, KB: 1024, MB: 1048576, GB: 1073741824, TB: 1099511627776 };
  function rowBytes(row) {
    const el = $('.size-label', row);
    const m = el && /([\d.]+)\s*(B|KB|MB|GB|TB)/i.exec(el.textContent);
    return m ? parseFloat(m[1]) * SIZE_UNITS[m[2].toUpperCase()] : -1;
  }
  function applySort() {
    const list = $('#file-list');
    const select = $('#sort-select');
    if (!list || !select) return;
    const rows = Array.from(list.children).filter((r) => r.classList.contains('list-item'));
    if (!rows.length) return;
    // Folders have no size, so a folder with only sub-folders has nothing to size-sort. Disable those options
    // there, show "Default order" instead of a stale saved choice (without overwriting it), and hide the control
    // entirely when there is nothing to reorder.
    const hasSizes = rows.some((r) => rowBytes(r) >= 0);
    $$('option', select).forEach((o) => { if (o.value.indexOf('size') === 0) o.disabled = !hasSizes; });
    let mode = store.get('cdn_sort_v1', 'default');
    if (!hasSizes && mode.indexOf('size') === 0) mode = 'default';
    select.value = $$('option', select).some((o) => o.value === mode && !o.disabled) ? mode : 'default';
    const wrap = select.closest('.select-wrap');
    if (wrap) wrap.hidden = rows.filter((r) => r.getAttribute('data-name') !== '..').length < 2;
    rows.forEach((r, i) => { if (!r.dataset.i) r.dataset.i = String(i); });
    const isUp = (r) => r.getAttribute('data-name') === '..';
    const isDir = (r) => !!$('.folder-link', r) && !$('.size-label', r);
    const byName = (a, b) => a.getAttribute('data-name').localeCompare(b.getAttribute('data-name'), undefined, { numeric: true, sensitivity: 'base' });
    const cmp = {
      'default': (a, b) => Number(a.dataset.i) - Number(b.dataset.i),
      'name': byName,
      'name-desc': (a, b) => byName(b, a),
      'size-desc': (a, b) => rowBytes(b) - rowBytes(a) || byName(a, b),
      'size-asc': (a, b) => rowBytes(a) - rowBytes(b) || byName(a, b),
    }[select.value] || byName;
    rows.sort((a, b) => (isUp(b) - isUp(a)) || (isDir(b) - isDir(a)) || cmp(a, b));
    const frag = document.createDocumentFragment();
    rows.forEach((r) => frag.appendChild(r));
    list.insertBefore(frag, list.firstChild);
  }

  async function onZip(btn) {
    if (btn.disabled) return;
    const batchId = btn.getAttribute('data-batch-id');
    const path = btn.getAttribute('data-path') || '';
    const statsUrl = batchId ? '/api/pack-info-batch/' + batchId : '/api/pack-info/' + path;
    const downloadUrl = batchId ? '/api/pack-batch/' + batchId : '/api/pack/' + path;
    const spinner = $('#zip-spinner');
    const label = $('#zip-btn-text');
    const labelHtml = label ? label.innerHTML : '';
    btn.disabled = true;
    if (spinner) spinner.style.display = 'block';
    if (label) label.textContent = 'Calculating…';
    try {
      const res = await fetch(statsUrl);
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || 'Failed to get file stats');
      const what = batchId ? 'this batch' : (path ? path.split('/').pop() : 'root');
      $('#zip-dialog-text').innerHTML =
        'Download <strong>' + esc(what) + '</strong> as a single .zip? It packages <strong>' + esc(data.file_count) +
        ' file(s)</strong> totalling <strong>' + esc(data.size_str) + '</strong>.';
      $('#zip-dialog-confirm').href = downloadUrl;
      openDialog('zip-dialog');
    } catch (err) {
      showErrorDialog(err.message);
    } finally {
      btn.disabled = false;
      if (spinner) spinner.style.display = 'none';
      if (label) label.innerHTML = labelHtml;
    }
  }
  function showErrorDialog(message) {
    const text = $('#error-dialog-text');
    if (text && openDialog('error-dialog')) text.textContent = message; else toast(message, { type: 'error' });
  }

  // Phones: keep the extension visible by truncating the middle of long names (CSS can only cut the end).
  const MOBILE_BP = 480;
  let measureCanvas = null;
  function textWidth(text, font) {
    if (!measureCanvas) measureCanvas = document.createElement('canvas');
    const ctx = measureCanvas.getContext('2d');
    ctx.font = font;
    return ctx.measureText(text).width;
  }
  function middleTruncate(full, maxWidth, font) {
    if (textWidth(full, font) <= maxWidth) return full;
    const dot = full.lastIndexOf('.');
    const hasExt = dot > 0 && dot < full.length - 1;
    const ext = hasExt ? full.slice(dot) : '';
    const base = hasExt ? full.slice(0, dot) : full;
    for (let head = base.length; head > 1; head--) {
      const cand = base.slice(0, head) + '...' + ext;
      if (textWidth(cand, font) <= maxWidth) return cand;
    }
    for (let end = full.length; end > 1; end--) {
      const cand = full.slice(0, end) + '...';
      if (textWidth(cand, font) <= maxWidth) return cand;
    }
    return full.slice(0, 1) + '...';
  }
  function applyTruncation() {
    const names = $$('.item-name');
    if (!names.length) return;
    const mobile = window.innerWidth <= MOBILE_BP;
    names.forEach((box) => {
      const a = box.querySelector('a[data-full-name]');
      const full = a && a.getAttribute('data-full-name');
      if (!a || !full) return;
      // phones cut the middle so the extension stays visible; wider screens use the CSS ellipsis
      if (!mobile) { if (a.textContent !== full) a.textContent = full; return; }
      const width = box.clientWidth;
      if (!width) return;
      const icon = box.querySelector('svg');
      const gap = parseFloat(getComputedStyle(box).columnGap) || 0;
      const avail = width - (icon ? icon.getBoundingClientRect().width : 0) - gap - 4;
      if (avail <= 0) return;
      const cs = getComputedStyle(a);
      const out = middleTruncate(full, avail, cs.fontStyle + ' ' + cs.fontWeight + ' ' + cs.fontSize + ' ' + cs.fontFamily);
      if (a.textContent !== out) a.textContent = out;
      if (!a.title) a.title = full;
    });
  }
  let truncRaf = 0;
  function scheduleTruncate() {
    cancelAnimationFrame(truncRaf);
    truncRaf = requestAnimationFrame(() => requestAnimationFrame(applyTruncation));
  }
  window.scheduleTruncate = scheduleTruncate;

  function applyPlaceholders() {
    const mobile = window.innerWidth <= MOBILE_BP;
    const f = $('#filter-input'); if (f) f.placeholder = mobile ? 'Search this folder...' : 'Search this folder... (press / to focus)';
    const s = $('#search-input'); if (s) s.placeholder = mobile ? 'Find files...' : 'Find a file anywhere in the CDN...';
  }
  let resizeTimer = 0;
  window.addEventListener('resize', () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => { scheduleTruncate(); applyPlaceholders(); }, 120);
  });

  // ---------------------------------------------------------------------------------------------
  // upload
  // ---------------------------------------------------------------------------------------------
  const MAX_FILE_BYTES = 200 * 1024 * 1024;

  function recordUpload(item) {
    try {
      const entries = store.json('cdn_uploads_v1');
      entries.unshift({ filename: item.filename, hf_path: item.hf_path, size: item.size, cdn_url: item.cdn_url, raw_url: item.raw_url, ts: Date.now() });
      store.set('cdn_uploads_v1', JSON.stringify(entries.slice(0, 50)));
    } catch (e) { /* ignore */ }
    // a new file exists now: refresh the cached tree so instant folder navigation shows it
    if (window.__cdnFast) window.__cdnFast.refresh(true);
  }
  const selectedFolder = () => { const a = $('#folder-picker .is-active'); return a ? a.getAttribute('data-folder') : 'uploads'; };
  function uploadError(msg) { const box = $('#error-box'); if (!box) return; box.textContent = msg; box.hidden = false; }
  function clearUploadError() { const box = $('#error-box'); if (box) { box.hidden = true; box.textContent = ''; } }

  function queueItem(name) {
    const li = document.createElement('li');
    li.className = 'queue-item';
    li.innerHTML = '<span class="queue-item__name"></span><span class="queue-item__status"></span><div class="queue-item__bar"><i></i></div>';
    li.firstChild.textContent = name;
    li.setAttribute('title', name);
    $('#results').prepend(li);
    return li;
  }
  function setStatus(li, html) { $('.queue-item__status', li).innerHTML = html; }
  function markDone(li, item) {
    li.className = 'queue-item is-done';
    li.innerHTML = '<span class="queue-item__name"></span><span class="queue-item__actions"><a href="/' + esc(item.hf_path) + '">View</a>' +
      '<a href="#" data-copy="' + esc(item.cdn_url || (location.origin + '/' + item.hf_path)) + '">Copy link</a></span>';
    li.firstChild.textContent = item.filename;
    const copy = $('[data-copy]', li);
    copy.addEventListener('click', (ev) => ev.preventDefault());
  }
  function markFailed(li, msg) {
    li.className = 'queue-item is-error';
    $('.queue-item__bar', li) && $('.queue-item__bar', li).remove();
    setStatus(li, ICON.alert + '<span>' + esc(msg || 'Failed') + '</span>');
  }

  async function handleFiles(fileList) {
    clearUploadError();
    const all = Array.from(fileList);
    const guard = window.cdnVideoGuard;
    // Videos are refused by the server only after the whole file is sent; say so now instead.
    const isVideo = await Promise.all(all.map((f) => (guard ? guard.isVideoFile(f) : false)));
    const videos = all.filter((f, i) => isVideo[i]).map((f) => f.name);
    const rest = all.filter((f, i) => !isVideo[i]);
    const files = rest.filter((f) => f.size <= MAX_FILE_BYTES);
    const rejected = rest.filter((f) => f.size > MAX_FILE_BYTES).map((f) => f.name);
    const notes = [];
    if (videos.length) notes.push('Videos are not allowed on this CDN, so nothing was uploaded for: ' + videos.join(', '));
    if (rejected.length) notes.push('Skipped ' + rejected.length + ' file(s) over ' + formatBytes(MAX_FILE_BYTES) + ': ' + rejected.join(', '));
    if (notes.length) uploadError(notes.join(' · '));
    if (!files.length) { const fi = $('#file-input'); if (fi) fi.value = ''; return; }

    const rows = new Map();
    files.forEach((f) => {
      const li = queueItem(f.name);
      setStatus(li, formatBytes(f.size) + ' · waiting…');
      rows.set(f.name, li);
    });

    const form = new FormData();
    files.forEach((f) => form.append('files', f));
    form.append('folder', selectedFolder());

    const xhr = new XMLHttpRequest();
    xhr.open('POST', '/api/put', true);
    xhr.upload.onprogress = (ev) => {
      if (!ev.lengthComputable) return;
      const pct = Math.round((ev.loaded / ev.total) * 100);
      rows.forEach((li) => {
        if (pct >= 100) { li.classList.add('is-saving'); setStatus(li, '<span class="spinner"></span><span>saving…</span>'); } else {
          setStatus(li, pct + '%');
          const bar = $('.queue-item__bar i', li); if (bar) bar.style.width = pct + '%';
        }
      });
    };
    xhr.onload = () => {
      const fileInput = $('#file-input'); if (fileInput) fileInput.value = '';
      if (xhr.status >= 200 && xhr.status < 300) {
        let data;
        try { data = JSON.parse(xhr.responseText); } catch (e) { uploadError('Invalid response from server.'); return; }
        const rowList = Array.from(rows.values());
        (data.files || []).forEach((item, idx) => {
          recordUpload(item);
          // match by name; if the server renamed the file, fall back to upload order so no row hangs on "waiting"
          const li = rows.get(item.filename) || rowList[idx];
          if (li) markDone(li, item);
        });
        if (data.batch_url) {
          const li = document.createElement('li');
          li.className = 'queue-item queue-item--group is-done';
          li.innerHTML = '<span class="queue-item__status">All ' + esc((data.files || []).length) + ' files uploaded. Group link:</span>' +
            '<a href="' + esc(data.batch_url) + '" target="_blank" rel="noopener">' + esc(data.batch_url) + '</a>';
          $('#results').prepend(li);
        }
        if ((data.files || []).length > 1) {
          const li = document.createElement('li');
          const btn = document.createElement('button');
          btn.type = 'button';
          btn.className = 'btn btn-sm btn-primary copy-all';
          btn.textContent = 'Copy all links';
          btn.setAttribute('data-copy', data.files.map((f) => f.cdn_url || (location.origin + '/' + f.hf_path)).join('\n'));
          li.appendChild(btn);
          $('#results').prepend(li);
        }
        toast(files.length === 1 ? 'Upload complete' : files.length + ' files uploaded');
      } else {
        let msg = 'Upload failed.';
        try { msg = JSON.parse(xhr.responseText).detail || msg; } catch (e) { /* keep default */ }
        uploadError(msg);
        rows.forEach((li) => markFailed(li, 'Failed'));
      }
    };
    xhr.onerror = () => { uploadError('Connection error.'); rows.forEach((li) => markFailed(li, 'Failed')); };
    xhr.send(form);
  }

  async function uploadFromUrl() {
    const input = $('#url-input');
    const btn = $('#url-upload-btn');
    if (!input || !btn) return;
    const url = input.value.trim();
    clearUploadError();
    if (!url) return;
    let label;
    try { label = decodeURIComponent(new URL(url).pathname.split('/').pop()) || url; } catch (e) { uploadError("That doesn't look like a valid URL."); return; }
    if (window.cdnVideoGuard && window.cdnVideoGuard.hasExtension(label)) { uploadError('Videos are not allowed on this CDN (' + label + ').'); return; }
    const li = queueItem(label);
    setStatus(li, '<span class="spinner"></span><span>fetching &amp; saving…</span>');
    li.classList.add('is-saving');
    btn.disabled = true;
    try {
      const resp = await fetch('/api/put-url', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ url, folder: selectedFolder() }) });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(data.detail || 'Upload from URL failed.');
      const item = data.files[0];
      recordUpload(item);
      markDone(li, item);
      input.value = '';
      toast('Upload complete');
    } catch (err) {
      markFailed(li, 'Failed');
      uploadError(err.message);
    } finally {
      btn.disabled = false;
    }
  }

  // drag & drop (delegated: the page can be swapped by Turbo at any time)
  document.addEventListener('dragover', (e) => { const z = e.target instanceof Element && e.target.closest('#dropzone'); if (z) { e.preventDefault(); z.classList.add('dragover'); } });
  document.addEventListener('dragleave', (e) => { const z = e.target instanceof Element && e.target.closest('#dropzone'); if (z && !z.contains(e.relatedTarget)) z.classList.remove('dragover'); });
  document.addEventListener('drop', (e) => {
    const z = e.target instanceof Element && e.target.closest('#dropzone');
    if (!z) return;
    e.preventDefault();
    z.classList.remove('dragover');
    if (e.dataTransfer && e.dataTransfer.files.length) handleFiles(e.dataTransfer.files);
  });
  document.addEventListener('paste', (e) => {
    if (document.body.dataset.page !== 'upload') return;
    const t = e.target;
    if (t instanceof HTMLInputElement || t instanceof HTMLTextAreaElement) return;
    const files = e.clipboardData && e.clipboardData.files;
    if (files && files.length) { e.preventDefault(); handleFiles(files); }
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && e.target instanceof HTMLInputElement && e.target.id === 'url-input') {
      const page = document.body.dataset.page;
      if (page === 'upload') { e.preventDefault(); uploadFromUrl(); } else if (page === 'shorten') { e.preventDefault(); shorten(); }
    }
  });

  // ---------------------------------------------------------------------------------------------
  // url shortener
  // ---------------------------------------------------------------------------------------------
  const PRIVATE_HOST_RE = /^(localhost|127(?:\.\d{1,3}){3}|0\.0\.0\.0|10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|172\.(?:1[6-9]|2\d|3[0-1])(?:\.\d{1,3}){2}|\[?::1\]?|.*\.localhost|.*\.local|.*\.lan)$/i;
  function isPrivateHost(raw) { try { return PRIVATE_HOST_RE.test(new URL(raw).hostname); } catch (e) { return false; } }
  function shortenError(msg) { const b = $('#error-box'); if (!b) return; b.textContent = msg; b.style.display = msg ? 'block' : 'none'; }
  function clearShortener() {
    const input = $('#url-input'); const group = $('#shorten-group'); const result = $('#result');
    if (input) { input.value = ''; input.focus(); }
    if (group) group.removeAttribute('data-has-text');
    shortenError('');
    if (result) result.hidden = true;
  }
  async function shorten() {
    const input = $('#url-input'); const btn = $('#shorten-btn'); const result = $('#result');
    if (!input || !btn || btn.disabled) return;
    const url = input.value.trim();
    shortenError('');
    if (result) result.hidden = true;
    if (!url) { shortenError('Please enter a URL.'); return; }
    if (!/^https:\/\//i.test(url)) { shortenError('Only https:// URLs are supported.'); return; }
    if (isPrivateHost(url)) { shortenError('Localhost and private network URLs cannot be shortened.'); return; }
    btn.disabled = true;
    btn.classList.add('is-loading');
    try {
      const res = await fetch('/api/shorten', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ url }) });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || 'Failed to shorten URL.');
      const link = $('#masked-link');
      link.href = '/mask/' + data.id;
      link.textContent = data.masked_url;
      $('#copy-btn').setAttribute('data-copy', data.masked_url);
      result.hidden = false;
    } catch (err) {
      shortenError(err.message || 'An unexpected error occurred.');
    } finally {
      btn.disabled = false;
      btn.classList.remove('is-loading');
    }
  }

  // ---------------------------------------------------------------------------------------------
  // history
  // ---------------------------------------------------------------------------------------------
  function relTime(ts) {
    if (!ts) return '';
    const mins = Math.round((Date.now() - ts) / 60000);
    if (mins < 1) return 'just now';
    if (mins < 60) return mins + 'm ago';
    if (mins < 1440) return Math.round(mins / 60) + 'h ago';
    return new Date(ts).toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
  }
  function historyRow(opts) {
    const dl = opts.download
      ? '<a href="/api/get/' + esc(opts.download) + '" class="download-icon" title="Download" aria-label="Download ' + esc(opts.name) + '" data-turbo="false">' + ICON.download + '</a>' : '';
    return '<div class="list-item" data-name="' + esc(opts.name) + '"><div class="item-name">' + (opts.dir ? ICON.folder : ICON.file) +
      '<a href="' + esc(opts.href) + '" class="' + (opts.dir ? 'folder-link' : 'file-link') + '" data-full-name="' + esc(opts.name) + '">' + esc(opts.name) + '</a></div>' +
      '<div class="item-meta">' + (opts.size ? '<span class="size-label">' + esc(opts.size) + '</span>' : '') +
      '<span class="when">' + esc(relTime(opts.ts)) + '</span>' + dl + '</div></div>';
  }
  function renderHistory() {
    const up = $('#history-uploads-list');
    const vis = $('#history-visited-list');
    if (up) {
      const items = store.json('cdn_uploads_v1');
      up.innerHTML = items.length
        ? items.map((i) => historyRow({ name: i.filename || String(i.hf_path || '').split('/').pop(), href: '/' + i.hf_path, size: i.size ? formatBytes(i.size) : '', ts: i.ts, download: i.hf_path })).join('')
        : '<div class="empty-state"><p>No uploads logged yet on this browser.</p></div>';
    }
    if (vis) {
      const items = store.json('cdn_visited_v1');
      vis.innerHTML = items.length
        ? items.map((i) => {
            const dir = i.type === 'folder';
            const name = dir ? String(i.path).split('/').pop() + '/' : (i.filename || String(i.path).split('/').pop());
            return historyRow({ name, href: '/' + i.path, ts: i.ts, dir, download: dir ? '' : i.path });
          }).join('')
        : '<div class="empty-state"><p>No visited links logged yet.</p></div>';
    }
    scheduleTruncate();
  }
  function switchTab(index, focus) {
    const tabs = $$('[data-history-tab]');
    if (!tabs.length) return;
    tabs.forEach((t, i) => {
      const on = i === index;
      t.classList.toggle('is-active', on);
      t.setAttribute('aria-selected', String(on));
      t.tabIndex = on ? 0 : -1;
      const panel = document.getElementById(t.getAttribute('aria-controls'));
      if (panel) panel.hidden = !on;
      if (on && focus) t.focus();
    });
  }

  // ---------------------------------------------------------------------------------------------
  // search
  // ---------------------------------------------------------------------------------------------
  let searchTimer = 0, searchCtl = null, searchSeq = 0;
  function searchStatus(html) {
    const el = $('#search-status');
    if (!el) return;
    el.hidden = !html;
    el.innerHTML = html || '';
  }
  function clearSearch() {
    const input = $('#search-input'); const group = $('#search-group'); const results = $('#search-results');
    if (input) { input.value = ''; input.focus(); }
    if (group) group.removeAttribute('data-has-text');
    if (results) results.innerHTML = '';
    searchStatus('');
  }
  function renderResults(items) {
    const box = $('#search-results');
    if (!box) return;
    if (!items.length) { box.innerHTML = ''; searchStatus('No matching files found. Try a different term.'); return; }
    searchStatus('<strong>' + items.length + '</strong> result' + (items.length !== 1 ? 's' : ''));
    box.innerHTML = items.map((it) => {
      const name = it.is_dir ? it.name + '/' : it.name;
      const dl = it.is_dir ? '' : '<a href="/api/get/' + esc(it.path) + '" class="download-icon" title="Download" aria-label="Download ' + esc(it.name) + '" data-turbo="false">' + ICON.download + '</a>';
      return '<div class="list-item list-item--stack" data-name="' + esc(it.name) + '"><div class="row-top"><div class="item-name">' + (it.is_dir ? ICON.folder : ICON.file) +
        '<a href="/' + esc(it.path) + '" class="' + (it.is_dir ? 'folder-link' : 'file-link') + '" data-full-name="' + esc(name) + '">' + esc(name) + '</a></div>' +
        '<div class="item-meta">' + (it.is_dir ? '' : '<span class="size-label">' + esc(it.size_str) + '</span>' + dl) + '</div></div>' +
        '<div class="result-path">' + esc(it.path) + '</div></div>';
    }).join('');
    scheduleTruncate();
  }
  function onSearchInput(input) {
    const term = input.value.trim();
    const group = $('#search-group');
    clearTimeout(searchTimer);
    if (group) { if (input.value.length) group.setAttribute('data-has-text', 'true'); else group.removeAttribute('data-has-text'); }
    if (!term) { const r = $('#search-results'); if (r) r.innerHTML = ''; searchStatus(''); return; }
    searchStatus('<span class="spinner"></span> Searching…');
    searchTimer = setTimeout(() => {
      const seq = ++searchSeq;
      if (searchCtl) searchCtl.abort();
      searchCtl = new AbortController();
      fetch('/api/find?q=' + encodeURIComponent(term), { signal: searchCtl.signal })
        .then((r) => r.json())
        .then((d) => { if (seq === searchSeq) renderResults(d.results || []); })
        .catch((err) => {
          if (err.name === 'AbortError' || seq !== searchSeq) return;
          const r = $('#search-results'); if (r) r.innerHTML = '';
          searchStatus('Search failed. Please try again.');
        });
    }, 300);
  }

  // ---------------------------------------------------------------------------------------------
  // file preview (text). Images, video, audio and PDF are plain elements rendered by the server.
  // ---------------------------------------------------------------------------------------------
  const PREVIEW_BYTES = 256 * 1024;
  const PREVIEW_LINES = 5000;

  async function loadTextPreview(box) {
    if (box.getAttribute('data-state') === 'done' || box.getAttribute('data-state') === 'loading') return;
    box.setAttribute('data-state', 'loading');
    const status = (msg) => { box.innerHTML = '<p class="preview__status"></p>'; box.firstChild.textContent = msg; box.classList.remove('is-skeleton'); box.setAttribute('aria-busy', 'false'); };
    try {
      const res = await fetch(box.getAttribute('data-text-src'));
      if (!res.ok) throw new Error('HTTP ' + res.status);
      const reader = res.body && res.body.getReader ? res.body.getReader() : null;
      let bytes, truncated = false;
      if (reader) {
        const chunks = []; let total = 0;
        for (;;) {
          const { done, value } = await reader.read();
          if (done) break;
          chunks.push(value); total += value.length;
          if (total >= PREVIEW_BYTES) { truncated = true; reader.cancel().catch(() => {}); break; }
        }
        bytes = new Uint8Array(Math.min(total, PREVIEW_BYTES));
        let off = 0;
        for (const c of chunks) { const part = c.subarray(0, Math.max(0, bytes.length - off)); bytes.set(part, off); off += part.length; if (off >= bytes.length) break; }
      } else {
        const buf = new Uint8Array(await res.arrayBuffer());
        truncated = buf.length > PREVIEW_BYTES;
        bytes = truncated ? buf.subarray(0, PREVIEW_BYTES) : buf;
      }
      const text = new TextDecoder('utf-8').decode(bytes);
      if (text.indexOf('\u0000') !== -1) { status("This file doesn't look like text, so there's no preview."); box.setAttribute('data-state', 'done'); return; }
      if (!text.trim()) { status('This file is empty.'); box.setAttribute('data-state', 'done'); return; }

      let lines = text.split(/\r?\n/);
      if (lines.length && lines[lines.length - 1] === '') lines.pop();
      if (lines.length > PREVIEW_LINES) { lines = lines.slice(0, PREVIEW_LINES); truncated = true; }
      // build with textContent so file contents can never become markup
      const pre = document.createElement('pre');
      pre.setAttribute('aria-label', 'File contents');
      const code = document.createElement('code');
      lines.forEach((l) => { const s = document.createElement('span'); s.className = 'ln'; s.textContent = l; code.appendChild(s); });
      pre.appendChild(code);
      const bar = document.createElement('div');
      bar.className = 'preview__bar';
      bar.innerHTML = '<span></span><button type="button" class="btn btn-sm" data-copy-preview title="Copy the whole file contents">' + ICON.copy + '<span>Copy code</span></button>';
      bar.firstChild.textContent = lines.length + ' line' + (lines.length !== 1 ? 's' : '') + (truncated ? ' · preview truncated' : '');
      // everything is built off-screen above, then swapped in at once (replacing the skeleton)
      box.replaceChildren(bar, pre);
      box.classList.remove('is-skeleton');
      box.classList.add('is-ready');
      box.setAttribute('aria-busy', 'false');
      box.setAttribute('data-state', 'done');
    } catch (err) {
      status("Couldn't load a preview. Use Open raw instead.");
      box.setAttribute('data-state', 'failed');
    } finally {
      settleFileView();
    }
  }
  document.addEventListener('click', async (e) => {
    const b = e.target instanceof Element && e.target.closest('[data-copy-preview]');
    if (!b) return;
    const code = $('code', b.closest('.preview__text'));
    const text = code ? Array.from(code.children).map((s) => s.textContent).join('\n') : '';
    const ok = await copyText(text);
    if (ok) { flashButton(b, 'Copied'); toast('Code copied'); } else toast('Could not copy', { type: 'error' });
  });
  // an image that fails to load (deleted upstream, blocked host) degrades to the plain no-preview state
  function imageFailed(box) {
    box.className = 'preview preview--none';
    box.innerHTML = '<div class="preview__none"><p>This image could not be loaded.</p></div>';
    settleFileView();
  }
  document.addEventListener('error', (e) => {
    const img = e.target;
    if (!(img instanceof HTMLImageElement)) return;
    const box = img.closest('.preview--image');
    if (box) imageFailed(box);
  }, true);
  // File pages show a whole-page skeleton and appear at once when the preview is ready, or after a short cap
  // so a huge image can never hold the links back.
  const REVEAL_CAP_MS = 700;
  function revealFileView(view) {
    if (!view.classList.contains('is-pending')) return;
    view.classList.remove('is-pending');
    view.classList.add('is-revealed');
    view.removeAttribute('aria-busy');
  }
  function settleFileView() {
    const view = $('.file-view.is-pending');
    if (!view) return;
    const waiting = $('.preview__text[data-state="idle"], .preview__text[data-state="loading"], .preview.is-loading', view);
    if (!waiting) { revealFileView(view); return; }
    if (!view._capTimer) view._capTimer = setTimeout(() => revealFileView(view), REVEAL_CAP_MS);
  }
  // images and PDFs sit behind a shimmer until they have loaded, then appear at once
  document.addEventListener('load', (e) => {
    const t = e.target;
    if (!(t instanceof HTMLImageElement || t instanceof HTMLIFrameElement)) return;
    const box = t.closest('.preview.is-loading');
    if (box) { box.classList.remove('is-loading'); settleFileView(); }
  }, true);
  function settleLoadingPreviews() {
    $$('.preview.is-loading').forEach((box) => {
      const img = $('img', box);
      if (img && img.complete) { if (img.naturalWidth > 0) box.classList.remove('is-loading'); else imageFailed(box); return; }
      // never leave a skeleton up forever (e.g. a PDF viewer that doesn't fire load)
      setTimeout(() => box.classList.remove('is-loading'), 8000);
    });
  }

  // ---------------------------------------------------------------------------------------------
  // folder view: list <-> grid (a per-browser choice; pure progressive enhancement, no markup changes)
  // ---------------------------------------------------------------------------------------------
  const VIEW_KEY = 'cdn_view_v1';
  function setView(view) {
    document.documentElement.setAttribute('data-view', view);
    const btn = $('#view-toggle');
    if (!btn) return;
    // the button shows the view you would switch TO
    btn.innerHTML = view === 'grid' ? ICON.list : ICON.grid;
    const label = view === 'grid' ? 'Switch to list view' : 'Switch to grid view';
    btn.setAttribute('aria-label', label);
    btn.setAttribute('title', label);
  }
  // Image thumbnails, only in grid view, so list view never downloads them. loading=lazy covers the rest.
  function addThumbs() {
    if (document.documentElement.getAttribute('data-view') !== 'grid') return;
    const base = (document.body.dataset.rawBase || '').replace(/\/+$/, '');
    $$('#file-list .list-item').forEach((row) => {
      const a = $('a.file-link', row);
      if (!a || $('.thumb', row) || !/\.(png|jpe?g|gif|webp|avif|svg)$/i.test(row.getAttribute('data-name') || '')) return;
      let path = a.getAttribute('href').replace(/^\/+/, '');
      try { path = decodeURIComponent(path); } catch (e) { /* keep as is */ }
      const img = document.createElement('img');
      img.className = 'thumb is-loading'; // skeleton until the picture arrives
      img.onload = () => img.classList.remove('is-loading');
      img.alt = '';
      img.loading = 'lazy';
      img.decoding = 'async';
      img.onerror = () => { img.remove(); row.classList.remove('has-thumb'); };
      const enc = path.split('/').map(encodeURIComponent).join('/');
      img.dataset.full = base + '/' + enc;
      img.src = /\.svg$/i.test(path) ? img.dataset.full : '/api/thumb/' + enc;
      row.classList.add('has-thumb');
      $('.item-name', row).prepend(img);
    });
  }
  function applyView() {
    const list = $('#file-list');
    const page = document.body && document.body.dataset.page;
    if (page !== 'listing' || !list) return;
    // tag file rows with their extension; the grid card draws it as a small badge on the icon
    $$('.list-item', list).forEach((row) => {
      if (row.hasAttribute('data-ext') || !$('.file-link', row)) return;
      const name = row.getAttribute('data-name') || '';
      const dot = name.lastIndexOf('.');
      if (dot > 0 && dot < name.length - 1) row.setAttribute('data-ext', name.slice(dot + 1, dot + 5).toUpperCase());
    });
    const actions = $('.listing-toolbar__actions');
    if (actions && !$('#view-toggle', actions)) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.id = 'view-toggle';
      btn.className = 'btn btn--icon';
      btn.setAttribute('data-action', 'view-toggle');
      actions.insertBefore(btn, actions.firstChild);
    }
    setView(store.get(VIEW_KEY, 'list') === 'grid' ? 'grid' : 'list');
    addThumbs();
    // phone-style floating upload button (shown on small screens only, by CSS)
    if (!$('#fab-upload')) {
      const fab = document.createElement('a');
      fab.id = 'fab-upload';
      fab.className = 'fab';
      fab.href = '/new';
      fab.setAttribute('aria-label', 'Upload files');
      fab.innerHTML = ICON.upload;
      document.body.appendChild(fab);
    }
  }

  // ---------------------------------------------------------------------------------------------
  // lifecycle
  // ---------------------------------------------------------------------------------------------
  // Footer: compare the running commit with the head of main on GitHub.
  // The answer is reused for 1 minute because GitHub allows only 60 anonymous calls an hour.
  let latestSha = null;
  let latestAt = 0;
  function checkCommit() {
    const el = document.getElementById('commit-status');
    if (!el) return;
    if (!latestSha || Date.now() - latestAt > 60000) {
      latestAt = Date.now();
      latestSha = fetch('https://api.github.com/repos/notamitgamer/cdnV2/commits/main', { cache: 'no-cache', headers: { Accept: 'application/vnd.github.sha' } })
        .then((r) => { if (!r.ok) throw new Error(r.status); return r.text(); });
      latestSha.catch(() => { latestSha = null; });
    }
    const svg = (path) => '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + path + '</svg>';
    const show = (state, text, path) => {
      el.className = 'commit-status ' + state;
      el.innerHTML = svg(path) + text;
      el.removeAttribute('aria-label');
    };
    latestSha.then(
      (sha) => (sha.trim() === el.dataset.sha ? show('is-latest', 'latest', '<circle cx="8" cy="8" r="6.25"/><path d="M5.25 8.25 7.25 10.25 10.75 6"/>') : show('is-outdated', 'update available', '<circle cx="8" cy="8" r="6.25"/><path d="M8 11V5.25M5.5 7.5 8 5l2.5 2.5"/>')),
      () => show('is-unknown', "couldn't check", '<circle cx="8" cy="8" r="6.25"/><path d="M8 4.75v3.75M8 11.25h.01"/>'),
    );
  }

  // re-check when the tab or installed app comes back to the front
  document.addEventListener('visibilitychange', () => { if (!document.hidden) checkCommit(); });

  function init() {
    checkCommit();
    applyPlaceholders();
    applySort();
    applyView();
    scheduleTruncate();
    const page = document.body && document.body.dataset.page;
    // scrollable code blocks must be reachable by keyboard
    $$('pre').forEach((el) => { if (!el.hasAttribute('tabindex')) el.setAttribute('tabindex', '0'); });
    // folder pages have no visible heading (the breadcrumb is the title); give assistive tech one
    if (page === 'listing' && !$('main h1')) {
      const name = decodeURIComponent(location.pathname.split('/').filter(Boolean).pop() || '');
      const main = $('#main');
      if (name && main) { const h = document.createElement('h1'); h.className = 'sr-only'; h.textContent = name; main.insertBefore(h, main.firstChild); }
    }
    if (page === 'history') renderHistory();
    $$('.preview__text[data-text-src]').forEach(loadTextPreview);
    settleLoadingPreviews();
    settleFileView();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init); else init();
  document.addEventListener('turbo:load', () => {
    if (window.Turbo && window.Turbo.setProgressBarDelay && !window.__cdnProgress) { window.__cdnProgress = true; window.Turbo.setProgressBarDelay(0); }
    document.body.classList.remove('turbo-loading');
    init();
  });
  document.addEventListener('turbo:visit', () => document.body.classList.add('turbo-loading'));
  document.addEventListener('turbo:submit-start', () => document.body.classList.add('turbo-loading'));
  document.addEventListener('turbo:before-render', () => document.body.classList.remove('turbo-loading'));
  document.addEventListener('turbo:render', () => { document.body.classList.remove('turbo-loading'); init(); });
  document.addEventListener('turbo:before-cache', () => {
    // don't freeze open menus into the cached snapshot
    closeMenus(null);
    $$('.preview__text[data-state="loading"]').forEach((el) => el.setAttribute('data-state', 'idle'));
  });

  // Tapping a file in a list: if the server takes more than a beat, show the file-page skeleton right away
  // (like GitHub) instead of leaving the old page dimmed. Fast or prefetched visits never flash it.
  let tappedFile = '';
  let skelTimer = 0;
  let savedMain = null;
  function showFileSkeleton() {
    const main = $('#main'); const tpl = $('#file-skel-tpl');
    if (!main || !tpl || savedMain) return;
    savedMain = { html: main.innerHTML, cls: main.className };
    const node = tpl.content.firstElementChild.cloneNode(true);
    node.classList.add('is-standalone');
    main.replaceChildren(node);
    main.setAttribute('aria-busy', 'true');
    window.scrollTo(0, 0);
  }
  function clearFileSkeleton(restore) {
    clearTimeout(skelTimer);
    const main = $('#main');
    if (restore && savedMain && main) { main.innerHTML = savedMain.html; main.className = savedMain.cls; main.removeAttribute('aria-busy'); }
    savedMain = null;
  }
  // Turbo only follows URLs that look like HTML, so a tap on /assets/app.js (or any file with an extension) would be
  // a full page reload: no skeleton, no smooth transition. File pages are ordinary HTML pages, so visit them through
  // Turbo's navigator ourselves. Anything unusual (modifier keys, new tab, Turbo missing) is left to the browser.
  function turboVisitFile(url) {
    const nav = window.Turbo && window.Turbo.session && window.Turbo.session.navigator;
    if (!nav || typeof nav.startVisit !== 'function') return false;
    try {
      // startVisit (unlike proposeVisit/Turbo.visit) skips the "looks like HTML" URL check
      const id = (window.crypto && crypto.randomUUID) ? crypto.randomUUID() : String(Date.now()) + Math.random();
      nav.startVisit(url, id);
      return true;
    } catch (err) { return false; }
  }
  document.addEventListener('click', (e) => {
    const a = e.target instanceof Element && e.target.closest('a.file-link');
    tappedFile = '';
    if (!a) return;
    const url = new URL(a.href, location.href);
    tappedFile = url.pathname;
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    if (a.target || url.origin !== location.origin) return;
    if (turboVisitFile(url)) e.preventDefault();
  }, true);
  document.addEventListener('turbo:visit', (e) => {
    clearFileSkeleton(true);
    const url = e.detail && e.detail.url;
    if (!tappedFile || !url) return;
    let path = ''; try { path = new URL(url).pathname; } catch (err) { return; }
    if (path !== tappedFile) return;
    skelTimer = setTimeout(showFileSkeleton, 140);
  });
  // the new page is about to replace this one: stop the timer, and never let Turbo cache the skeleton
  document.addEventListener('turbo:before-cache', () => clearFileSkeleton(true));
  document.addEventListener('turbo:before-render', () => { clearTimeout(skelTimer); savedMain = null; tappedFile = ''; });

  if ('serviceWorker' in navigator) {
    window.addEventListener('load', () => {
      navigator.serviceWorker.register('/static/sw.js').catch((err) => console.error('service worker registration failed:', err));
    });
  }
})();

// File page: "Copy short link". Delegated, so it survives Turbo page swaps.
document.addEventListener('click', async (e) => {
  const btn = e.target.closest && e.target.closest('[data-shorten]');
  if (!btn || btn.disabled) return;
  const label = btn.querySelector('span');
  btn.disabled = true;
  label.textContent = 'Shortening...';
  try {
    const res = await fetch('/api/shorten', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ url: btn.dataset.shorten }) });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || 'Could not shorten the link');
    try {
      await navigator.clipboard.writeText(data.masked_url);
      label.textContent = 'Copied';
    } catch (err) {
      window.CDN.toast(data.masked_url); // clipboard blocked: show it to copy by hand
      label.textContent = 'Copy short link';
    }
  } catch (err) {
    label.textContent = 'Copy short link';
    window.CDN.toast(err.message, { type: 'error' });
  }
  btn.disabled = false;
});

// File page: details card for visitors who came through a short link, and closing the Share menu.
(function () {
  'use strict';
  function reveal() {
    const card = document.querySelector('.share-info');
    if (card) card.hidden = !new URLSearchParams(location.search).has('shared');
  }
  document.addEventListener('turbo:load', reveal);
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', reveal); else reveal();
  document.addEventListener('click', (e) => {
    document.querySelectorAll('details.share[open]').forEach((d) => { if (!d.contains(e.target)) d.open = false; });
  });
})();

/* Custom sort dropdown. The hidden <select> stays the source of truth; clicks are delegated so
   fast-navigation and Turbo-restored markup keep working. */
(function () {
    function sync() {
        var s = document.getElementById('sort-select');
        if (!s) return;
        var dd = s.parentNode.parentNode.querySelector('.sortdd');
        if (!dd) {
            s.classList.add('is-replaced');
            dd = document.createElement('details');
            dd.className = 'sortdd';
            dd.innerHTML = '<summary aria-label="Sort by"><span></span></summary><div class="sortdd__menu"></div>';
            Array.prototype.forEach.call(s.options, function (o) {
                var b = document.createElement('button');
                b.type = 'button';
                b.value = o.value;
                b.textContent = o.text;
                dd.lastChild.appendChild(b);
            });
            // outside the <label>, so a click on the menu is not forwarded to the select
            s.parentNode.parentNode.insertBefore(dd, s.parentNode.nextSibling);
            var icon = s.parentNode.querySelector('svg');
            if (icon) {
                dd.firstChild.appendChild(icon.cloneNode(true)).style.cssText = 'position:absolute;left:0.6rem;top:50%;transform:translateY(-50%);pointer-events:none';
                s.parentNode.style.display = 'none';
            }
        }
        var label = s.options[s.selectedIndex].text, sum = dd.firstChild.firstChild;
        if (sum.textContent !== label) sum.textContent = label;
        dd.querySelectorAll('button').forEach(function (b) {
            var on = String(b.value === s.value);
            if (b.getAttribute('aria-pressed') !== on) b.setAttribute('aria-pressed', on);
        });
    }
    document.addEventListener('click', function (e) {
        var b = e.target.closest('.sortdd__menu button');
        var open = document.querySelector('.sortdd[open]');
        if (b) {
            var s = document.getElementById('sort-select');
            s.value = b.value;
            s.dispatchEvent(new Event('change', { bubbles: true }));
            sync();
        }
        if (open && (b || !open.contains(e.target))) open.open = false;
    });
    new MutationObserver(sync).observe(document.documentElement, { childList: true, subtree: true });
    sync();
})();

/* Row menu, Type/Added columns, sortable headers, previous/next file. All added on top of the server
   markup, so the fast-navigation templates stay unchanged. */
(function () {
    var cache = {};
    function folder(dir) {
        if (!cache[dir]) {
            cache[dir] = fetch('/api/folder?path=' + encodeURIComponent(dir))
                .then(function (r) { return r.ok ? r.json() : Promise.reject(); })
                .catch(function () { delete cache[dir]; return []; });
        }
        return cache[dir];
    }
    function enc(p) { return p.split('/').map(encodeURIComponent).join('/'); }
    function el(tag, cls, text) {
        var n = document.createElement(tag);
        n.className = cls;
        if (text) n.textContent = text;
        return n;
    }
    function menu(path) {
        var d = el('details', 'share row-menu');
        d.innerHTML = '<summary aria-label="More actions">⋮</summary><div class="share__menu">' +
            '<button type="button" class="btn" data-k="page">Copy CDN link</button>' +
            '<button type="button" class="btn" data-k="raw">Copy raw link</button>' +
            '<button type="button" class="btn" data-k="short">Copy short link</button>' +
            '<a class="btn" data-turbo="false">Download</a></div>';
        var svg = function (body) { return '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + body + '</svg>'; };
        var copy = '<rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>';
        var icons = [copy, copy, '<path d="M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7"/><path d="M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7"/>', '<path d="M12 15V3"/><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="m7 10 5 5 5-5"/>'];
        d.querySelectorAll('.share__menu .btn').forEach(function (b, i) { b.innerHTML = svg(icons[i]) + '<span>' + b.textContent + '</span>'; });
        var page = location.origin + '/' + enc(path);
        d.querySelector('[data-k=page]').setAttribute('data-copy', page);
        d.querySelector('[data-k=raw]').setAttribute('data-copy', document.body.getAttribute('data-raw-base') + '/' + enc(path));
        d.querySelector('[data-k=short]').setAttribute('data-shorten', page);
        d.querySelector('a').href = '/api/get/' + enc(path);
        return d;
    }
    function listing() {
        var list = document.getElementById('file-list');
        if (!list || document.body.getAttribute('data-page') !== 'listing') return;
        if (!list.parentNode.querySelector('.cols')) {
            var head = el('div', 'cols');
            head.innerHTML = '<button type="button" data-sort="name">Name</button><span class="col-type">Type</span>' +
                '<span class="col-date">Added</span><button type="button" data-sort="size">Size</button><span></span>';
            list.parentNode.insertBefore(head, list);
        }
        list.querySelectorAll('.list-item').forEach(function (row) {
            var meta = row.querySelector('.item-meta');
            if (!meta || meta.querySelector('.col-type')) return;
            var link = row.querySelector('.file-link');
            var name = row.getAttribute('data-name');
            var dot = name.lastIndexOf('.');
            var type = el('span', 'col-type', !link ? 'Folder' : dot > 0 ? name.slice(dot + 1).toUpperCase() : 'File');
            var date = el('span', 'col-date', '—');
            meta.insertBefore(date, meta.firstChild);
            meta.insertBefore(type, date);
            if (!link) { meta.append(el('span', 'col-pad col-pad--size'), el('span', 'col-pad col-pad--act')); return; }
            var path = decodeURIComponent(link.getAttribute('href').slice(1));
            meta.appendChild(menu(path));
            folder(path.split('/').slice(0, -1).join('/')).then(function (files) {
                var f = files.find(function (x) { return x.name === name; });
                if (f && f.ts) date.textContent = new Date(f.ts * 1000).toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' });
            });
        });
    }
    function pager() {
        var head = document.querySelector('.file-view__content');
        if (!head || head.querySelector('.pager')) return;
        var box = el('nav', 'pager');
        head.appendChild(box);
        var path = decodeURIComponent(location.pathname.slice(1));
        var parts = path.split('/'), name = parts.pop(), dir = parts.join('/');
        folder(dir).then(function (files) {
            var names = files.map(function (f) { return f.name; }).sort(function (a, b) { return a.localeCompare(b); });
            var i = names.indexOf(name);
            if (i < 0 || names.length < 2) return;
            [['prev', i - 1, '‹ Previous'], ['next', i + 1, 'Next ›']].forEach(function (s) {
                if (!names[s[1]]) return;
                var a = el('a', 'pager__card pager__card--' + s[0]);
                a.append(el('small', '', s[2]), el('span', '', names[s[1]]));
                a.rel = s[0];
                a.href = '/' + enc((dir ? dir + '/' : '') + names[s[1]]);
                a.title = names[s[1]];
                box.appendChild(a);
            });
        });
    }
    function go(rel) {
        var a = document.querySelector('.pager a[rel=' + rel + ']');
        if (a) a.click();
    }
    document.addEventListener('keydown', function (e) {
        if (e.altKey || e.ctrlKey || e.metaKey || (e.target.closest && e.target.closest('input,textarea,select,video,audio,pre'))) return;
        if (e.key === 'ArrowLeft') go('prev');
        if (e.key === 'ArrowRight') go('next');
    });
    var start = null;
    document.addEventListener('touchstart', function (e) {
        var t = e.touches[0];
        start = e.touches.length === 1 && e.target.closest('.preview--image') ? [t.clientX, t.clientY] : null;
    }, { passive: true });
    document.addEventListener('touchend', function (e) {
        if (!start) return;
        var t = e.changedTouches[0], x = t.clientX - start[0], y = t.clientY - start[1];
        start = null;
        if (Math.abs(x) > 60 && Math.abs(x) > 2 * Math.abs(y)) go(x > 0 ? 'prev' : 'next');
    });
    document.addEventListener('click', function (e) {
        var b = e.target.closest('.cols [data-sort]');
        var s = document.getElementById('sort-select');
        if (!b || !s) return;
        var v = b.getAttribute('data-sort') === 'name' ? (s.value === 'name-desc' ? 'name' : 'name-desc') : (s.value === 'size-desc' ? 'size-asc' : 'size-desc');
        s.value = v;
        s.dispatchEvent(new Event('change', { bubbles: true }));
    });
    function arrows() {
        var s = document.getElementById('sort-select');
        var head = document.querySelector('.cols');
        if (s && head) head.setAttribute('data-mode', s.value);
    }
    document.addEventListener('change', function (e) { if (e.target.id === 'sort-select') arrows(); });
    function run() { listing(); pager(); arrows(); }
    new MutationObserver(run).observe(document.documentElement, { childList: true, subtree: true });
    run();
})();

/* A tap outside an open share sheet only closes it; it must not also open the file underneath. */
window.addEventListener('click', function (e) {
    var open = document.querySelector('details.share[open]');
    if (!open || open.contains(e.target)) return;
    e.preventDefault();
    e.stopImmediatePropagation();
    open.open = false;
}, true);
