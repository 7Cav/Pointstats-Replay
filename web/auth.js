// Account menu in the header of every page: who is logged in, admin panel, my account, log out.
(async () => {
  let me = null;
  try { const r = await fetch('/api/me', { credentials: 'same-origin' }); if (r.ok) me = await r.json(); } catch {}
  if (!me) return;
  const header = document.querySelector('header'); if (!header) return;
  const css = document.createElement('style');
  css.textContent = `.acct { margin-left: auto; display: flex; align-items: center; gap: 6px; font-size: 13px; color: #9aa39b; }
    .acct b { color: #e6e8e3; font-weight: 600; } .acct .role { font-size: 11px; border: 1px solid #2c342e; border-radius: 9px; padding: 0 6px; }
    .acct a, .acct button { color: #9aa39b; text-decoration: none; background: transparent; border: 1px solid transparent; border-radius: 6px; padding: 3px 7px; font: inherit; cursor: pointer; min-width: 0; }
    .acct a:hover, .acct button:hover { color: #e6e8e3; border-color: #2c342e; } .acct a.on { color: #e6e8e3; box-shadow: inset 0 -2px 0 #d9b44a; }`;
  document.head.appendChild(css);
  const esc = s => String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const box = document.createElement('div'); box.className = 'acct';
  box.innerHTML = `<b>${esc(me.username)}</b>${me.role === 'admin' ? '<span class="role">admin</span>' : ''}` +
    (me.role === 'admin' ? `<a href="/admin" class="${location.pathname === '/admin' ? 'on' : ''}">Admin panel</a>` : '') +
    `<a href="/account" class="${location.pathname === '/account' ? 'on' : ''}">My account</a><button id="logoutBtn">Log out</button>`;
  // the replay page already pushes the score to the right: put the menu before it
  const score = header.querySelector('.score');
  if (score) { box.style.marginLeft = '12px'; score.style.marginLeft = 'auto'; header.appendChild(box); } else header.appendChild(box);
  document.getElementById('logoutBtn').onclick = async () => { try { await fetch('/logout', { method: 'POST', credentials: 'same-origin' }); } catch {} location.href = '/login'; };
})();
