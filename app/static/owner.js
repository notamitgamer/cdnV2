/* Owner tools. Shown only while you are signed in at /admin (the session cookie lasts 30 days).
 * A small bar on every page: upload into the folder you are looking at (button or drag and drop),
 * make a new folder, and a delete button on each row. Everything goes through the /api/admin/files/*
 * endpoints, which also accept the session cookie. Visitors never see any of this. */
(function () {
  'use strict';
  var owner = null; // null = not checked yet, then true / false
  var friend = null; // name of the upload-token holder signed in on this browser, if any

  function $(sel, root) { return (root || document).querySelector(sel); }

  function currentDir() {
    var z = document.getElementById('download-zip-btn');
    if (z) return (z.getAttribute('data-path') || '').replace(/^\/+|\/+$/g, '');
    return 'uploads';
  }

  function css() {
    if (document.getElementById('owner-css')) return;
    var s = document.createElement('style');
    s.id = 'owner-css';
    s.textContent =
      '#owner-bar{position:fixed;left:12px;bottom:12px;z-index:200;display:flex;flex-wrap:wrap;gap:6px;align-items:center;max-width:calc(100vw - 24px);' +
      'padding:8px 10px;background:var(--surface-2,#19191b);border:1px solid var(--border,#333);border-radius:10px;font:13px/1.3 system-ui,sans-serif;color:var(--text,#eee)}' +
      '#owner-bar button,#owner-bar a{font:inherit;color:inherit;background:var(--surface-3,#242427);border:1px solid var(--border,#333);border-radius:6px;padding:5px 9px;cursor:pointer;text-decoration:none}' +
      '#owner-bar button:hover,#owner-bar a:hover{border-color:var(--border-strong,#57575c)}' +
      '#owner-bar .o-status{color:var(--muted,#a9a9b0);max-width:60vw;overflow-wrap:anywhere}' +
      '.owner-del{margin-left:8px;background:none;border:1px solid var(--border,#333);color:var(--muted,#a9a9b0);border-radius:6px;padding:0 7px;cursor:pointer;font:14px/20px system-ui}' +
      '.owner-del:hover{color:var(--danger,#ff6b6b);border-color:var(--danger,#ff6b6b)}' +
      'html.owner-drag body{outline:2px dashed var(--accent,#b7a2fb);outline-offset:-6px}';
    document.head.appendChild(s);
  }

  function status(msg) { var el = $('#owner-bar .o-status'); if (el) el.textContent = msg || ''; }

  function ago(t) {
    var d = Math.max(0, Math.floor(Date.now() / 1000) - t);
    if (d < 120) return 'just now';
    if (d < 7200) return Math.floor(d / 60) + ' min ago';
    if (d < 172800) return Math.floor(d / 3600) + ' h ago';
    return Math.floor(d / 86400) + ' days ago';
  }

  // One row per signed-in device: name, last use and a button. Built with textContent, never innerHTML.
  function deviceRows(ul, devices, label, onClick) {
    ul.textContent = '';
    devices.forEach(function (d) {
      var li = document.createElement('li');
      li.style.cssText = 'display:flex;gap:8px;align-items:center;justify-content:space-between;padding:6px 0;border-top:1px solid var(--border,#333)';
      var span = document.createElement('span');
      span.textContent = d.label + (d.current ? ' (this device)' : '') + ' - last used ' + ago(d.last);
      li.appendChild(span);
      if (!d.current) {
        var b = document.createElement('button');
        b.type = 'button'; b.className = 'btn'; b.textContent = label;
        b.addEventListener('click', function () { onClick(d.handle); });
        li.appendChild(b);
      }
      ul.appendChild(li);
    });
    ul.hidden = !devices.length;
  }

  async function postRaw(url, body) {
    var r = await fetch(url, { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    var j = {};
    try { j = await r.json(); } catch (e) { /* not JSON */ }
    return { ok: r.ok, status: r.status, j: j };
  }

  async function post(url, body) {
    var r = await fetch(url, {
      method: 'POST', credentials: 'same-origin',
      headers: body instanceof FormData ? {} : { 'Content-Type': 'application/json' },
      body: body instanceof FormData ? body : JSON.stringify(body)
    });
    var j = {};
    try { j = await r.json(); } catch (e) { /* not JSON */ }
    if (!r.ok) throw new Error(j.detail || ('HTTP ' + r.status));
    return j;
  }

  async function uploadFiles(files) {
    files = Array.prototype.slice.call(files || []);
    if (!files.length) return;
    var dir = currentDir(), last = '', done = 0, failed = [];
    for (var i = 0; i < files.length; i++) {
      status('Uploading ' + (i + 1) + '/' + files.length + ': ' + files[i].name + ' …');
      var fd = new FormData();
      fd.append('file', files[i]);
      fd.append('folder', dir);
      fd.append('keep_name', 'true');
      try { var j = await post('/api/admin/files/upload', fd); last = j.raw_url || ''; done++; }
      catch (e) { failed.push(files[i].name + ' (' + e.message + ')'); }
    }
    if (done === 1 && last && navigator.clipboard) { try { await navigator.clipboard.writeText(last); } catch (e) { /* ignore */ } }
    if (failed.length) { status('Done ' + done + ', failed: ' + failed.join('; ')); return; }
    status('Uploaded ' + done + (done === 1 && last ? ' - link copied' : ''));
    setTimeout(function () { location.reload(); }, done === 1 ? 900 : 400);
  }

  async function newFolder() {
    var name = prompt('New folder inside "/' + currentDir() + '":');
    if (!name) return;
    name = name.trim().replace(/^\/+|\/+$/g, '');
    if (!name) return;
    var dir = currentDir();
    try { await post('/api/admin/files/mkdir', { path: dir ? dir + '/' + name : name }); location.reload(); }
    catch (e) { status('Could not create folder: ' + e.message); }
  }

  async function logout() {
    try { await post('/api/admin/logout', {}); } catch (e) { /* ignore */ }
    owner = false;
    unmount();
  }

  function mountBar() {
    if (document.getElementById('owner-bar')) return;
    css();
    var bar = document.createElement('div');
    bar.id = 'owner-bar';
    bar.setAttribute('data-turbo-permanent', '');
    bar.innerHTML =
      '<button type="button" data-o="upload">Upload here</button>' +
      '<button type="button" data-o="mkdir">New folder</button>' +
      '<a href="/admin" data-turbo="false">Admin</a>' +
      '<button type="button" data-o="logout">Log out</button>' +
      '<span class="o-status"></span>' +
      '<input type="file" multiple hidden>';
    document.body.appendChild(bar);
    var input = $('input', bar);
    bar.addEventListener('click', function (e) {
      var b = e.target.closest('[data-o]');
      if (!b) return;
      var a = b.getAttribute('data-o');
      if (a === 'upload') input.click();
      else if (a === 'mkdir') newFolder();
      else if (a === 'logout') logout();
    });
    input.addEventListener('change', function () { uploadFiles(input.files); input.value = ''; });
  }

  function unmount() {
    var bar = document.getElementById('owner-bar');
    if (bar) bar.remove();
    document.querySelectorAll('.owner-del').forEach(function (b) { b.remove(); });
  }

  function decorateRows() {
    if (!owner) return;
    document.querySelectorAll('.list-item').forEach(function (row) {
      if (row.hasAttribute('data-owner-del')) return;
      var a = $('a[data-full-name]', row);
      var meta = $('.item-meta', row);
      if (!a || !meta) return;
      row.setAttribute('data-owner-del', '');
      var path = decodeURIComponent(a.getAttribute('href') || '').replace(/^\/+|\/+$/g, '');
      if (!path) return;
      var b = document.createElement('button');
      b.type = 'button';
      b.className = 'owner-del';
      b.title = 'Delete ' + path;
      b.setAttribute('aria-label', 'Delete ' + path);
      b.textContent = '\u00d7';
      b.addEventListener('click', async function (e) {
        e.preventDefault(); e.stopPropagation();
        if (!confirm('Delete "' + path + '" from the CDN? This cannot be undone.')) return;
        try { await post('/api/admin/files/delete', { path: path }); location.reload(); }
        catch (err) { status('Could not delete: ' + err.message); }
      });
      meta.appendChild(b);
    });
  }

  var observer = null;
  function watchRows() {
    if (observer || !window.MutationObserver) return;
    var t = null;
    observer = new MutationObserver(function () { clearTimeout(t); t = setTimeout(decorateRows, 50); });
    observer.observe(document.body, { childList: true, subtree: true });
  }

  function onDragOver(e) {
    if (!owner || !e.dataTransfer || Array.prototype.indexOf.call(e.dataTransfer.types || [], 'Files') < 0) return;
    e.preventDefault();
    document.documentElement.classList.add('owner-drag');
  }
  function onDragLeave(e) { if (!e.relatedTarget) document.documentElement.classList.remove('owner-drag'); }
  function onDrop(e) {
    document.documentElement.classList.remove('owner-drag');
    if (!owner || !e.dataTransfer || !e.dataTransfer.files || !e.dataTransfer.files.length) return;
    if (e.target.closest && e.target.closest('#dropzone')) return; // the /upload page handles its own drops
    e.preventDefault();
    uploadFiles(e.dataTransfer.files);
  }

  // Random id this browser keeps, so signing in again (or after the cookie is cleared) reuses its device slot.
  function deviceId() {
    try {
      var d = localStorage.getItem('cdn_device');
      if (!d || d.length < 8) {
        d = (window.crypto && crypto.randomUUID) ? crypto.randomUUID() : (Date.now().toString(36) + Math.random().toString(36).slice(2) + Math.random().toString(36).slice(2));
        localStorage.setItem('cdn_device', d);
      }
      return d;
    } catch (e) { return Math.random().toString(36).slice(2) + Math.random().toString(36).slice(2); }
  }

  async function refreshDevices() {
    var ul = document.getElementById('token-devs'), count = document.getElementById('token-count');
    try {
      var r = await fetch('/api/friend/devices', { credentials: 'same-origin', cache: 'no-store' });
      if (!r.ok) return;
      var j = await r.json();
      count.textContent = '\u00b7 signed in on ' + j.devices.length + ' of ' + j.max + ' device' + (j.max === 1 ? '' : 's');
      deviceRows(ul, j.devices, 'Sign out', async function (h) {
        await postRaw('/api/friend/devices/remove', { handle: h });
        refreshDevices();
      });
    } catch (e) { /* ignore */ }
  }

  // Upload page: friends paste the token they were given; it signs them in for up to 30 days.
  function tokenUI() {
    var box = document.getElementById('token-box');
    if (!box) return;
    var inn = document.getElementById('token-in');
    box.hidden = owner || !!friend;
    inn.hidden = owner || !friend;
    if (friend) {
      document.getElementById('token-name').textContent = friend;
      refreshDevices();
    }
    if (box.getAttribute('data-wired')) return;
    box.setAttribute('data-wired', '1');
    var input = document.getElementById('token-input'), msg = document.getElementById('token-msg');
    var choose = document.getElementById('token-choose');
    async function signIn(removeHandle) {
      var t = input.value.trim();
      if (!t) return;
      msg.textContent = 'Checking...';
      var r = await postRaw('/api/friend/login', { token: t, device: deviceId(), remove: removeHandle || '' });
      if (r.ok) { location.reload(); return; }
      msg.textContent = r.j.detail || ('HTTP ' + r.status);
      if (r.status === 409 && r.j.devices) {
        deviceRows(choose, r.j.devices, 'Sign out', function (h) { signIn(h); });
      } else { choose.hidden = true; }
    }
    document.getElementById('token-btn').addEventListener('click', function () { signIn(''); });
    input.addEventListener('keydown', function (e) { if (e.key === 'Enter') signIn(''); });
    document.getElementById('token-out').addEventListener('click', async function (e) {
      e.preventDefault();
      try { await post('/api/friend/logout', {}); } catch (err) { /* ignore */ }
      location.reload();
    });
  }

  async function init() {
    if (owner === null) {
      try {
        var r = await fetch('/api/admin/me', { credentials: 'same-origin', cache: 'no-store' });
        var me = r.ok ? await r.json() : {};
        owner = me.owner === true;
        friend = me.friend || null;
      } catch (e) { owner = false; }
      if (owner) {
        document.addEventListener('dragover', onDragOver);
        document.addEventListener('dragleave', onDragLeave);
        document.addEventListener('drop', onDrop);
        watchRows();
      }
    }
    if (owner) { mountBar(); decorateRows(); }
    tokenUI();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init); else init();
  document.addEventListener('turbo:load', init);
  document.addEventListener('turbo:render', init);
})();
