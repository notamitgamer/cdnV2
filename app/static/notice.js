/* Site-wide announcement bar. Text is set on /admin, read from /api/notice and re-checked every 10 s. */
(function () {
  if (window.__notice) return;
  window.__notice = true;
  var KEY = 'notice-dismissed', current = null;

  function dismissed() { try { return localStorage.getItem(KEY); } catch (e) { return null; } }

  function paint() {
    var old = document.getElementById('site-notice');
    var n = current, show = n && n.on && n.text && dismissed() !== String(n.id);
    if (old && show && old.dataset.id === String(n.id)) return;
    if (old) old.remove();
    if (!show) return;
    var bar = document.createElement('div');
    bar.id = 'site-notice'; bar.dataset.id = n.id; bar.setAttribute('role', 'region'); bar.setAttribute('aria-label', 'Announcement');
    bar.style.cssText = 'display:flex;gap:8px;align-items:flex-start;padding:8px 12px;background:#2b2008;color:#ffd58a;border-bottom:1px solid #5c4413;font-size:14px;line-height:1.45;position:relative;z-index:60';
    var msg = document.createElement('span');
    msg.style.cssText = 'flex:1;text-align:center;overflow-wrap:anywhere';
    msg.textContent = n.text;
    if (n.link) {
      var a = document.createElement('a');
      a.href = n.link; a.textContent = 'Know more';
      a.style.cssText = 'color:inherit;text-decoration:underline;margin-left:8px;font-weight:600';
      msg.appendChild(a);
    }
    var x = document.createElement('button');
    x.type = 'button'; x.textContent = '\u00d7'; x.setAttribute('aria-label', 'Dismiss announcement');
    x.style.cssText = 'background:none;border:0;color:inherit;font-size:20px;line-height:1;cursor:pointer;min-height:0;padding:0 4px';
    x.onclick = function () { try { localStorage.setItem(KEY, String(n.id)); } catch (e) {} current = null; bar.remove(); };
    bar.appendChild(msg); bar.appendChild(x);
    document.body.insertBefore(bar, document.body.firstChild);
  }

  function load() {
    if (document.hidden) return;
    fetch('/api/notice', { cache: 'no-store' }).then(function (r) { return r.ok ? r.json() : null; })
      .then(function (j) { if (j) { current = j; paint(); } }).catch(function () {});
  }

  document.addEventListener('turbo:load', function () { paint(); load(); });
  document.addEventListener('visibilitychange', load);
  window.addEventListener('notice-changed', load);
  setInterval(load, 10000);
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', load); else load();
})();
