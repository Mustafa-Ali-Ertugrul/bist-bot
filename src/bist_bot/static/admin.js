/* BIST Bot – Admin page logic (CSP-safe, no inline handlers) */
(function () {
  'use strict';

  function authHeaders() {
    var t = localStorage.getItem('bistbot_token');
    return t ? { 'Authorization': 'Bearer ' + t, 'Content-Type': 'application/json' } : {};
  }

  function esc(s) {
    return String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  // Non-blocking status line: alert() froze the whole admin console and had to
  // be dismissed before the refreshed table could be read.
  function notify(message, isError) {
    var el = document.getElementById('admin-status');
    if (!el) {
      el = document.createElement('div');
      el.id = 'admin-status';
      el.className = 'fixed top-24 right-6 z-[9999] max-w-sm px-space-md py-space-sm rounded-lg shadow-2xl font-label-code text-label-code bg-surface-container-highest';
      document.body.appendChild(el);
    }
    el.textContent = message;
    el.classList.toggle('text-error', !!isError);
    el.classList.toggle('text-primary', !isError);
    el.style.display = 'block';
    clearTimeout(notify._timer);
    notify._timer = setTimeout(function () { el.style.display = 'none'; }, 6000);
  }

  function loadAdminUsers() {
    var body = document.getElementById('admin-users-body');
    var q = (document.getElementById('admin-user-search') || {}).value || '';
    fetch('/api/admin/users?q=' + encodeURIComponent(q), { headers: authHeaders() }).then(function (res) {
      if (res.status === 403) {
        if (body) body.innerHTML = '<tr><td colspan="6" class="py-space-md text-center text-error">Yetkisiz erişim.</td></tr>';
        return;
      }
      return res.json().then(function (data) {
        if (!res.ok || !Array.isArray(data.users) || !data.users.length) {
          if (body) body.innerHTML = '<tr><td colspan="6" class="py-space-md text-center text-outline">Kullanıcı bulunamadı.</td></tr>';
          return;
        }
        body.innerHTML = data.users.map(function (u) {
          return '<tr class="border-t border-surface-container-highest/40">' +
            '<td class="py-space-2xs pr-space-sm font-label-code text-label-code">' + esc(u.id) + '</td>' +
            '<td class="py-space-2xs pr-space-sm">' + esc(u.email) + '</td>' +
            '<td class="py-space-2xs pr-space-sm">' + esc(u.role) + '</td>' +
            '<td class="py-space-2xs pr-space-sm text-primary font-bold">' + esc(u.plan) + (u.active ? '' : ' (pasif)') + '</td>' +
            '<td class="py-space-2xs pr-space-sm font-label-code text-label-code">' + esc(u.plan_expires_at || '—') + '</td>' +
            '<td class="py-space-2xs"><div class="flex gap-space-2xs">' +
            '<button class="px-space-xs py-space-3xs rounded bg-surface-container-high font-label-code text-label-code" data-action="set-plan" data-user-id="' + u.id + '" data-plan="pro">Pro</button>' +
            '<button class="px-space-xs py-space-3xs rounded bg-surface-container-high font-label-code text-label-code" data-action="set-plan" data-user-id="' + u.id + '" data-plan="pro_plus">Pro+</button>' +
            '</div></td></tr>';
        }).join('');
      });
    }).catch(function () {
      if (body) body.innerHTML = '<tr><td colspan="6" class="py-space-md text-center text-error">Bağlantı hatası.</td></tr>';
    });
  }

  function setUserPlan(userId, plan) {
    fetch('/api/admin/users/' + userId + '/plan', {
      method: 'POST', headers: authHeaders(), body: JSON.stringify({ plan: plan })
    }).then(function (res) {
      return res.json().then(function (data) {
        if (res.ok) {
          notify('Plan güncellendi: ' + data.plan + ' (bitiş: ' + data.plan_expires_at + ')', false);
          loadAdminUsers();
        } else {
          notify('Hata: ' + (data.message || res.status), true);
        }
      });
    }).catch(function () { notify('Bağlantı hatası.', true); });
  }

  function loadAdminRequests() {
    var body = document.getElementById('admin-requests-body');
    fetch('/api/admin/requests?status=pending', { headers: authHeaders() }).then(function (res) {
      if (res.status === 403) {
        if (body) body.innerHTML = '<tr><td colspan="7" class="py-space-md text-center text-error">Yetkisiz erişim.</td></tr>';
        return;
      }
      return res.json().then(function (data) {
        if (!res.ok || !Array.isArray(data.requests) || !data.requests.length) {
          if (body) body.innerHTML = '<tr><td colspan="7" class="py-space-md text-center text-outline">Bekleyen ödeme yok.</td></tr>';
          return;
        }
        body.innerHTML = data.requests.map(function (r) {
          return '<tr class="border-t border-surface-container-highest/40">' +
            '<td class="py-space-2xs pr-space-sm font-label-code text-label-code">' + esc(r.id) + '</td>' +
            '<td class="py-space-2xs pr-space-sm">' + esc(r.email) + '</td>' +
            '<td class="py-space-2xs pr-space-sm text-primary font-bold">' + esc(r.plan) + '</td>' +
            '<td class="py-space-2xs pr-space-sm">' + esc(r.amount_try) + ' TL</td>' +
            '<td class="py-space-2xs pr-space-sm font-label-code text-label-code">' + esc(r.reference) + '</td>' +
            '<td class="py-space-2xs pr-space-sm font-label-code text-label-code">' + esc(r.created_at) + '</td>' +
            '<td class="py-space-2xs"><div class="flex gap-space-2xs">' +
            '<button class="px-space-xs py-space-3xs rounded bg-primary text-on-primary font-label-code text-label-code" data-action="decide" data-request-id="' + r.id + '" data-approve="true">Onayla</button>' +
            '<button class="px-space-xs py-space-3xs rounded bg-surface-container-high font-label-code text-label-code" data-action="decide" data-request-id="' + r.id + '" data-approve="false">Reddet</button>' +
            '</div></td></tr>';
        }).join('');
      });
    }).catch(function () {
      if (body) body.innerHTML = '<tr><td colspan="7" class="py-space-md text-center text-error">Bağlantı hatası.</td></tr>';
    });
  }

  function decideRequest(requestId, approve) {
    var box = document.getElementById('admin-invite-box');
    fetch('/api/admin/requests/' + requestId + (approve ? '/approve' : '/reject'), {
      method: 'POST', headers: authHeaders()
    }).then(function (res) {
      return res.json().then(function (data) {
        if (!res.ok) {
          notify('Hata: ' + (data.message || res.status), true);
          return;
        }
        if (approve && data.invite_link && box) {
          box.classList.remove('hidden');
          box.textContent = 'Pro+ davet linki (tek kullanımlık, 48s): ' + data.invite_link;
        }
        loadAdminRequests();
        loadAdminUsers();
      });
    }).catch(function () { notify('Bağlantı hatası.', true); });
  }

  function loadCoverage() {
    var status = document.getElementById('admin-coverage-status');
    fetch('/api/admin/data-coverage', { headers: authHeaders() }).then(function (res) {
      if (res.status === 403) {
        if (status) status.textContent = 'Yetkisiz erişim.';
        return;
      }
      return res.json().then(function (data) {
        if (!res.ok) {
          if (status) status.textContent = data.message || 'Kapsam okunamadı.';
          return;
        }
        var setText = function (id, value) {
          var el = document.getElementById(id);
          if (el) el.textContent = value == null ? '—' : String(value);
        };
        setText('coverage-instruments', data.instrument_count);
        setText('coverage-bars', data.bars_as_of || 'yok');
        setText('coverage-snapshots', data.snapshots_as_of || 'yok');
        setText('coverage-kap', data.kap_as_of || 'yok');
        if (status) {
          status.textContent = 'Fiyatı eksik: ' + (data.missing_bars_count || 0) +
            ' · Temeli eksik: ' + (data.missing_fundamentals_count || 0);
        }
        var missing = document.getElementById('coverage-missing');
        if (missing) {
          var parts = [];
          if ((data.missing_bars_codes || []).length) {
            parts.push('Fiyat yok: ' + data.missing_bars_codes.join(', '));
          }
          if ((data.missing_fundamentals_codes || []).length) {
            parts.push('Temel veri yok: ' + data.missing_fundamentals_codes.join(', '));
          }
          missing.textContent = parts.join(' · ');
        }
      });
    }).catch(function () {
      if (status) status.textContent = 'Bağlantı hatası.';
    });
  }

  // ── Event delegation (CSP-safe: no inline onclick needed) ──
  document.addEventListener('DOMContentLoaded', function () {
    loadAdminRequests();
    loadAdminUsers();
    loadCoverage();
    var refreshCoverageBtn = document.getElementById('admin-refresh-coverage');
    if (refreshCoverageBtn) refreshCoverageBtn.addEventListener('click', function () { loadCoverage(); });

    // Refresh buttons
    var refreshUsersBtn = document.getElementById('admin-refresh-users');
    if (refreshUsersBtn) refreshUsersBtn.addEventListener('click', function () { loadAdminUsers(); });
    var refreshRequestsBtn = document.getElementById('admin-refresh-requests');
    if (refreshRequestsBtn) refreshRequestsBtn.addEventListener('click', function () { loadAdminRequests(); });

    // Delegated click handler for dynamically rendered buttons
    document.addEventListener('click', function (e) {
      var setPlanBtn = e.target.closest('[data-action="set-plan"]');
      if (setPlanBtn) {
        e.preventDefault();
        setUserPlan(setPlanBtn.getAttribute('data-user-id'), setPlanBtn.getAttribute('data-plan'));
        return;
      }
      var decideBtn = e.target.closest('[data-action="decide"]');
      if (decideBtn) {
        e.preventDefault();
        decideRequest(decideBtn.getAttribute('data-request-id'), decideBtn.getAttribute('data-approve') === 'true');
      }
    });
  });
})();
