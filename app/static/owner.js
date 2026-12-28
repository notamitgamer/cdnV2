/* Upload-token sign-in for the /new page. Friends paste the token they were given; it signs them in for up to 30 days.
 * The owner does not upload, make folders or delete from the public pages any more: all of that lives at /admin only. */
(function () {
  'use strict';
  var owner = null; // null = not checked yet, then true / false
  var open = false; // no dashboard on this server, so nothing needs a sign-in
  var friend = null; // name of the upload-token holder signed in on this browser, if any

  function $(sel, root) { return (root || document).querySelector(sel); }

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

  // Friends paste the token they were given; it signs them in for up to 30 days.
  function tokenUI() {
    document.documentElement.toggleAttribute('data-signed-in', !!(owner || friend || open));
    var box = document.getElementById('token-box');
    if (!box) return;
    var inn = document.getElementById('token-in');
    box.hidden = owner || !!friend || open;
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
        open = me.open === true;
      } catch (e) { owner = false; }
    }
    tokenUI();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init); else init();
  document.addEventListener('turbo:load', init);
  document.addEventListener('turbo:render', init);
})();

/* Login button (header and sidebar). Shows a spinner while we ask the server who is signed in, then a login icon
 * (or a shield for the owner). Both open /admin. Without JS it stays a plain link to /admin. */
(function () {
  'use strict';
  var state = null; // null = not asked yet, then 'owner' | 'out'
  var asking = false;

  function paint() {
    var els = document.querySelectorAll('.js-login');
    for (var i = 0; i < els.length; i++) {
      var el = els[i];
      var s = state === null ? (asking ? 'wait' : 'out') : state;
      el.setAttribute('data-state', s);
      el.setAttribute('href', state === 'owner' ? '/admin' : '/login');
      var label = state === 'owner' ? 'Open dashboard' : 'Sign in';
      el.setAttribute('aria-label', label); el.setAttribute('title', label);
    }
  }

  function ask() {
    if (state !== null) return paint();
    if (asking) return paint();
    asking = true; paint();
    fetch('/api/admin/me', { credentials: 'same-origin', cache: 'no-store' })
      .then(function (r) { return r.ok ? r.json() : {}; })
      .then(function (j) { state = j.owner === true ? 'owner' : 'out'; })
      .catch(function () { state = 'out'; })
      .then(function () { asking = false; paint(); });
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', ask); else ask();
  document.addEventListener('turbo:load', ask);
  document.addEventListener('turbo:render', ask);
})();
