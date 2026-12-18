/*!
 * cdnV2 side pane: a GitHub-style file tree for browsing, and a Tools list for the other pages.
 *
 * - The markup is static (templates/_sidebar.html) and marked data-turbo-permanent, so Turbo keeps this
 *   element (and everything built in it) across page visits; expanded folders do not reset on each click.
 * - The tree comes from the file index fasttree.js already keeps in localStorage (cdn_fast_v1), so there
 *   are no extra requests. If the tree is unavailable (too large, not fetched yet) the pane still shows
 *   the tools, and picks the tree up as soon as it arrives (the "cdn:tree" event).
 * - Everything user-controlled (file names) is inserted with textContent, never as HTML.
 */
(function () {
  'use strict';
  if (window.__cdnPane) return;
  window.__cdnPane = true;

  const K_PANE = 'cdn_pane_v1';
  const K_TREE = 'cdn_fast_v1';
  const MAX_ROWS = 500; // per expanded folder; the rest is one click away on the folder's own page
  const DESKTOP = window.matchMedia ? window.matchMedia('(min-width: 821px)') : { matches: true, addEventListener() {} };

  const $ = (s, r) => (r || document).querySelector(s);
  const $$ = (s, r) => Array.from((r || document).querySelectorAll(s));

  const ls = {
    get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* storage blocked */ } },
    del(k) { try { localStorage.removeItem(k); } catch (e) { /* ignore */ } },
    json(k) { try { const v = JSON.parse(localStorage.getItem(k) || 'null'); return v == null ? [] : v; } catch (e) { return []; } },
  };

  // --- icons (static markup only) ----------------------------------------------------------------
  const PATHS = {
    folder: '<path d="M22 21H2V3h7l2 3h11z"/>',
    file: '<path d="M14.5 2H4v20h16V7.5z"/><polyline points="14 2 14 8 20 8"/>',
    chevron: '<polyline points="9 18 15 12 9 6"/>',
    link: '<path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/>',
    clock: '<circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/>',
    sync: '<polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/><path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"/>',
    book: '<path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/><path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z"/>',
    bars: '<line x1="6" y1="20" x2="6" y2="12"/><line x1="12" y1="20" x2="12" y2="4"/><line x1="18" y1="20" x2="18" y2="9"/>',
    shield: '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>',
    home: '<path d="M3 9l9-7 9 7v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/><polyline points="9 22 9 12 15 12 15 22"/>',
  };
  function icon(name, size, filled) {
    const s = document.createElement('span');
    s.className = 'pane-ico pane-ico--' + name;
    s.setAttribute('aria-hidden', 'true');
    s.innerHTML = '<svg width="' + (size || 16) + '" height="' + (size || 16) + '" viewBox="0 0 24 24" fill="' + (filled ? 'currentColor' : 'none') +
      '" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">' + PATHS[name] + '</svg>';
    return s;
  }
  function el(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }
  const hrefFor = (path) => '/' + path.split('/').map(encodeURIComponent).join('/');
  const baseName = (p) => p.split('/').pop();

  // --- the tree (read from fasttree's cache) -------------------------------------------------------
  let rawSeen = null;
  let index = null; // Map: folder path -> { dirs: string[], files: string[] }
  function getIndex() {
    const raw = ls.get(K_TREE);
    if (raw === rawSeen) return index;
    rawSeen = raw;
    index = null;
    if (!raw) return null;
    try {
      const saved = JSON.parse(raw);
      const files = saved && saved.tree && saved.tree.files;
      if (!Array.isArray(files)) return null;
      const m = new Map();
      const get = (p) => { let f = m.get(p); if (!f) m.set(p, (f = { dirs: new Set(), files: [] })); return f; };
      get('');
      for (const entry of files) {
        const path = entry[0];
        if (typeof path !== 'string' || baseName(path) === '.gitattributes') continue;
        const segs = path.split('/');
        const name = segs.pop();
        let acc = '';
        for (const seg of segs) {
          const next = acc ? acc + '/' + seg : seg;
          get(acc).dirs.add(seg);
          get(next);
          acc = next;
        }
        get(acc).files.push(name);
      }
      const cmp = (a, b) => a.toLowerCase() < b.toLowerCase() ? -1 : a.toLowerCase() > b.toLowerCase() ? 1 : 0;
      for (const f of m.values()) { f.dirs = Array.from(f.dirs).sort(cmp); f.files.sort(cmp); }
      index = m;
    } catch (e) { index = null; }
    return index;
  }

  // --- state ---------------------------------------------------------------------------------------
  const state = { expanded: new Set(['']), lastPath: null, cur: { kind: 'other', path: '', page: '' } };

  function current() {
    const page = (document.body && document.body.dataset.page) || '';
    let path = '';
    try { path = decodeURIComponent(location.pathname); } catch (e) { path = location.pathname; }
    path = path.replace(/^\/+|\/+$/g, '');
    if (page === 'listing') return { kind: 'folder', path, page };
    if (page === 'file') return { kind: 'file', path, page };
    return { kind: 'other', path: '', page };
  }

  function sync() {
    state.cur = current();
    const moved = state.lastPath !== location.pathname;
    state.lastPath = location.pathname;
    if (moved) {
      const c = state.cur;
      if (c.kind !== 'other') {
        const segs = c.path ? c.path.split('/') : [];
        if (c.kind === 'file') segs.pop();
        let acc = '';
        for (const s of segs) { acc = acc ? acc + '/' + s : s; state.expanded.add(acc); }
      }
    }
    render(moved);
  }

  // --- rendering -----------------------------------------------------------------------------------
  function row(opts) {
    const r = el('div', 'pane-row' + (opts.active ? ' is-active' : ''));
    if (opts.depth) r.style.paddingLeft = (0.4 + opts.depth * 0.7) + 'rem';
    if (opts.twisty) {
      const t = el('button', 'pane-twisty' + (opts.open ? ' is-open' : ''));
      t.type = 'button';
      t.setAttribute('data-pane-expand', opts.path);
      t.setAttribute('aria-label', (opts.open ? 'Collapse ' : 'Expand ') + (opts.label || 'root'));
      t.setAttribute('aria-expanded', String(!!opts.open));
      t.appendChild(icon('chevron', 14));
      r.appendChild(t);
    } else {
      r.appendChild(el('span', 'pane-twisty pane-twisty--none'));
    }
    const a = el('a', 'pane-link' + (opts.isFile ? ' file-link' : ''));
    a.href = opts.href;
    if (opts.active) a.setAttribute('aria-current', 'page');
    a.appendChild(icon(opts.icon, 16));
    a.appendChild(el('span', 'pane-link__text', opts.label));
    a.title = opts.title || opts.label;
    r.appendChild(a);
    return r;
  }

  function renderTree(body) {
    const idx = getIndex();
    if (!idx) {
      body.appendChild(el('p', 'pane-empty', 'The file tree is not loaded yet. It appears here as soon as it is ready.'));
      return;
    }
    const c = state.cur;
    const frag = document.createDocumentFragment();
    const walk = (path, depth) => {
      const f = idx.get(path);
      if (!f) return;
      let shown = 0;
      for (const d of f.dirs) {
        if (shown >= MAX_ROWS) break;
        const p = path ? path + '/' + d : d;
        const open = state.expanded.has(p);
        frag.appendChild(row({ icon: 'folder', label: d, href: hrefFor(p), path: p, depth, twisty: true, open, active: c.kind === 'folder' && c.path === p }));
        shown++;
        if (open) walk(p, depth + 1);
      }
      for (const n of f.files) {
        if (shown >= MAX_ROWS) break;
        const p = path ? path + '/' + n : n;
        frag.appendChild(row({ icon: 'file', label: n, href: hrefFor(p), path: p, depth, isFile: true, active: c.kind === 'file' && c.path === p }));
        shown++;
      }
      const total = f.dirs.length + f.files.length;
      if (total > shown) {
        const more = el('a', 'pane-more', '+' + (total - shown) + ' more, open the folder');
        more.href = hrefFor(path);
        more.style.marginLeft = (0.4 + depth * 0.7 + 1.6) + 'rem';
        frag.appendChild(more);
      }
    };
    frag.appendChild(row({ icon: 'home', label: 'root', title: 'All files', href: '/', path: '', twisty: true, open: state.expanded.has(''), active: c.kind === 'folder' && !c.path }));
    if (state.expanded.has('')) walk('', 1);
    // one wrapper that is as wide as the longest name, so long names scroll sideways instead of being cut off
    const wrap = el('div', 'pane-tree');
    wrap.appendChild(frag);
    body.appendChild(wrap);
  }

  function render(scrollToActive) {
    const pane = $('#pane');
    const body = $('#pane-body');
    if (!pane || !body) return;
    const keep = body.scrollTop;
    body.replaceChildren();
    renderTree(body);
    body.scrollTop = keep;
    $$('[data-foot]', pane).forEach((a) => {
      const on = state.cur.page === a.getAttribute('data-foot');
      a.classList.toggle('is-active', on);
      if (on) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
    });
    if (scrollToActive) {
      const a = $('.pane-row.is-active', body);
      if (a && a.scrollIntoView) a.scrollIntoView({ block: 'nearest' });
    }
  }

  // --- open / close --------------------------------------------------------------------------------
  const root = document.documentElement;
  function setOpen(open) {
    if (open) root.setAttribute('data-pane-open', ''); else root.removeAttribute('data-pane-open');
    $$('.nav-toggle').forEach((b) => b.setAttribute('aria-expanded', String(open)));
  }
  function toggle() {
    if (DESKTOP.matches) {
      root.removeAttribute('data-peek');
      const off = root.getAttribute('data-pane') === 'off';
      if (off) { root.removeAttribute('data-pane'); ls.set(K_PANE, 'on'); } else { root.setAttribute('data-pane', 'off'); ls.set(K_PANE, 'off'); }
      $$('.nav-toggle').forEach((b) => b.setAttribute('aria-expanded', String(off)));
    } else {
      setOpen(!root.hasAttribute('data-pane-open'));
      if (root.hasAttribute('data-pane-open')) { const first = $('#pane a'); if (first) first.focus({ preventScroll: true }); }
    }
  }

  document.addEventListener('click', (e) => {
    const t = e.target instanceof Element ? e.target : null;
    if (!t) return;
    const tog = t.closest('[data-action="pane-toggle"]');
    if (tog) { e.preventDefault(); e.stopPropagation(); toggle(); return; }
    const exp = t.closest('[data-pane-expand]');
    if (exp) {
      const p = exp.getAttribute('data-pane-expand');
      if (state.expanded.has(p)) state.expanded.delete(p); else state.expanded.add(p);
      render(false);
      return;
    }
    // following a link inside the drawer closes it (phones)
    if (t.closest('#pane a[href]') && !DESKTOP.matches) setOpen(false);
  });

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && root.hasAttribute('data-pane-open')) { setOpen(false); const b = $('.nav-toggle'); if (b) b.focus(); }
  });

  // phones: the drawer follows your finger while you swipe it shut, and the backdrop fades with it
  const paneEl = $('#pane'), backdrop = $('.pane-backdrop');
  let sx = null, sy = 0, st = 0, dx = 0, dragging = false;
  const reset = () => {
    if (paneEl) { paneEl.style.transform = ''; paneEl.style.transition = ''; }
    if (backdrop) { backdrop.style.opacity = ''; backdrop.style.transition = ''; }
  };
  document.addEventListener('touchstart', (e) => {
    const inPane = e.target instanceof Element && e.target.closest('#pane');
    if (!inPane || DESKTOP.matches || e.touches.length !== 1 || !root.hasAttribute('data-pane-open')) { sx = null; return; }
    sx = e.touches[0].clientX; sy = e.touches[0].clientY; st = Date.now(); dx = 0; dragging = false;
  }, { passive: true });
  document.addEventListener('touchmove', (e) => {
    if (sx == null || !paneEl) return;
    const x = e.touches[0].clientX - sx, y = e.touches[0].clientY - sy;
    if (!dragging) {
      if (Math.abs(x) < 8 && Math.abs(y) < 8) return;
      if (Math.abs(y) > Math.abs(x) || x > 0) { sx = null; return; } // vertical scroll or wrong way: leave it alone
      dragging = true;
      paneEl.style.transition = 'none';
      if (backdrop) backdrop.style.transition = 'none';
    }
    dx = Math.min(0, x);
    const w = paneEl.offsetWidth || 300;
    paneEl.style.transform = 'translateX(' + dx + 'px)';
    if (backdrop) backdrop.style.opacity = String(Math.max(0, 1 + dx / w));
  }, { passive: true });
  const endSwipe = () => {
    if (sx == null) return;
    const w = (paneEl && paneEl.offsetWidth) || 300, fast = dragging && Math.abs(dx) / Math.max(1, Date.now() - st) > 0.5;
    const shut = dragging && (Math.abs(dx) > w * 0.3 || fast);
    sx = null; dragging = false;
    reset();            // CSS takes over with its own transition, from the finger's position
    if (shut) setOpen(false);
  };
  document.addEventListener('touchend', endSwipe, { passive: true });
  document.addEventListener('touchcancel', endSwipe, { passive: true });

  // --- desktop: small labels, peek-open on hover (mouse only) and a draggable edge ----------------
  const FINE = window.matchMedia ? window.matchMedia('(hover: hover) and (pointer: fine)') : { matches: false };
  const collapsed = () => DESKTOP.matches && root.getAttribute('data-pane') === 'off';

  const tip = document.createElement('div');
  tip.className = 'rail-tip'; tip.setAttribute('role', 'tooltip');
  document.body.appendChild(tip);
  let tipTimer = 0;
  function hideTip() { clearTimeout(tipTimer); tip.classList.remove('is-on'); }
  function showTip(el, delay) {
    hideTip();
    const text = el.getAttribute('data-tip');
    if (!text || !DESKTOP.matches) return;
    if (el.closest('#pane') && (!collapsed() || root.hasAttribute('data-peek'))) return; // labels are already visible
    tipTimer = setTimeout(() => {
      tip.textContent = text;
      const r = el.getBoundingClientRect();
      const below = !el.closest('#pane');
      tip.style.left = (below ? Math.max(8, r.left) : r.right + 10) + 'px';
      tip.style.top = (below ? r.bottom + 8 : r.top + r.height / 2 - 14) + 'px';
      tip.classList.add('is-on');
    }, delay);
  }
  const tipTarget = (t) => (t instanceof Element ? t.closest('#pane [data-tip], .nav-toggle') : null);
  const tipText = (el) => {
    if (el.classList.contains('nav-toggle')) el.setAttribute('data-tip', root.getAttribute('data-pane') === 'off' ? 'Open sidebar' : 'Close sidebar');
  };
  document.addEventListener('pointerover', (e) => {
    if (e.pointerType !== 'mouse') return;
    const el = tipTarget(e.target); if (!el) return;
    tipText(el); showTip(el, 120);
  });
  document.addEventListener('pointerout', (e) => { if (tipTarget(e.target)) hideTip(); });
  document.addEventListener('focusin', (e) => {
    const el = tipTarget(e.target);
    if (el && e.target.matches && e.target.matches(':focus-visible')) { tipText(el); showTip(el, 0); }
  });
  document.addEventListener('focusout', hideTip);
  document.addEventListener('click', hideTip, true);

  // peek: rest the mouse on the collapsed rail and it opens over the page; leave and it closes
  let peekIn = 0, peekOut = 0;
  const peekOn = () => { if (collapsed() && !root.classList.contains('pane-resizing')) { hideTip(); root.setAttribute('data-peek', ''); } };
  const peekOff = () => { root.removeAttribute('data-peek'); };
  if (paneEl) {
    paneEl.addEventListener('pointerenter', (e) => {
      if (e.pointerType !== 'mouse' || !FINE.matches) return;
      clearTimeout(peekOut); clearTimeout(peekIn); peekIn = setTimeout(peekOn, 450);
    });
    paneEl.addEventListener('pointerleave', (e) => {
      if (e.pointerType !== 'mouse') return;
      clearTimeout(peekIn); clearTimeout(peekOut); peekOut = setTimeout(peekOff, 220);
    });
    paneEl.addEventListener('focusin', (e) => { if (e.target.matches && e.target.matches(':focus-visible')) peekOn(); });
    paneEl.addEventListener('focusout', (e) => { if (!paneEl.contains(e.relatedTarget)) peekOff(); });
  }
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') peekOff(); });

  // drag the sidebar's right edge to resize (kept in localStorage; double-click resets)
  const K_W = 'cdn_pane_w_v1', W_MIN = 240, W_MAX = 520, W_DEFAULT = 342;
  const setW = (w, save) => {
    w = Math.max(W_MIN, Math.min(W_MAX, Math.round(w)));
    root.style.setProperty('--pane-w', w + 'px');
    if (save) ls.set(K_W, String(w));
    return w;
  };
  const grip = $('.pane__resizer');
  if (grip) {
    grip.addEventListener('pointerdown', (e) => {
      if (e.button !== 0 || !DESKTOP.matches) return;
      e.preventDefault();
      grip.setPointerCapture(e.pointerId);
      root.classList.add('pane-resizing'); hideTip();
    });
    grip.addEventListener('pointermove', (e) => { if (root.classList.contains('pane-resizing')) setW(e.clientX, false); });
    const done = (e) => {
      if (!root.classList.contains('pane-resizing')) return;
      root.classList.remove('pane-resizing');
      try { grip.releasePointerCapture(e.pointerId); } catch (err) { /* already released */ }
      setW(parseInt(getComputedStyle(root).getPropertyValue('--pane-w'), 10) || W_DEFAULT, true);
    };
    grip.addEventListener('pointerup', done);
    grip.addEventListener('pointercancel', done);
    grip.addEventListener('dblclick', () => { setW(W_DEFAULT, false); ls.del(K_W); });
    grip.addEventListener('keydown', (e) => {
      if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
      e.preventDefault();
      const cur = parseInt(getComputedStyle(root).getPropertyValue('--pane-w'), 10) || W_DEFAULT;
      setW(cur + (e.key === 'ArrowRight' ? 16 : -16), true);
    });
  }

  const onChange = () => { setOpen(false); };
  if (DESKTOP.addEventListener) DESKTOP.addEventListener('change', onChange);

  // --- lifecycle -----------------------------------------------------------------------------------
  document.addEventListener('turbo:load', () => { setOpen(false); sync(); });
  document.addEventListener('cdn:tree', () => render(false));
  window.addEventListener('storage', (e) => { if (e.key === K_TREE) render(false); });
  try { localStorage.removeItem('cdn_bookmarks_v1'); } catch (e) { /* bookmarks were removed; drop the old key */ }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', sync); else sync();
})();
